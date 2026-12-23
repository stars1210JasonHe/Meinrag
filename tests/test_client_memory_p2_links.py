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


def _later(env, cid, text, fact):
    """A third talk with one fact. Returns send(old, new, also=(old, new, kw), **kw) -> by_relation."""
    sid = env.add(cid, text, "2026-04-01T09:00:00+00:00")["session_id"]
    r = env.submit(cid, {sid: json.dumps({"facts": [fact]}, ensure_ascii=False)})
    assert r.status_code == 200 and r.json()["kept"] == 1, r.text
    inp = env.get(cid, "links-input")
    n = _numbers(inp)

    def send(old, new, also=None, **kw):
        pairs = [(old, new, kw), *([also] if also else [])]
        r = _send(env, cid, inp, [{"old": n[o], "new": n[w], **k} for o, w, k in pairs])
        assert r.status_code == 200, r.text
        return r.json()["by_relation"]
    return send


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


def test_a_deadline_leaves_the_list_only_when_all_of_it_moved(case):
    """The whole deadline moved: listed once, its older date beside it. Only part moved: the
    older one stays with its own date, since the code cannot tell which part the date was for."""
    env, cid, send = case
    new = "证据目录改到5月20日"
    f = _fact("deadline_todo", new, "证据目录改成2026-05-20之前交", "2026-05-20")
    later = _later(env, cid, "律师：证据目录改成2026-05-20之前交。\n客户：好的，我知道了。\n", f)
    assert later(EVIDENCE, new, kind="full", withdrawal="改成2026-05-20之前") == {"supersedes": 1}
    o = env.get(cid, "open-items")
    assert [(i["text"], i["act_by"]) for i in o["items"]] == [(new, "2026-05-20"), (HEARING, "2026-06-20")]
    assert o["items"][0]["changes"][0]["text"] == EVIDENCE and [i["text"] for i in o["changed_items"]] == [EVIDENCE]
    assert later(EVIDENCE, new, kind="part", still="目录里的合同原件还是5月10日") == {"amends": 1}
    o = env.get(cid, "open-items")
    assert [(i["text"], i["act_by"]) for i in o["items"]][:2] == [(EVIDENCE, "2026-05-10"), (new, "2026-05-20")]
    assert o["items"][0]["changed_by"][0]["still_holds"] == "目录里的合同原件还是5月10日" and o["changed_items"] == []


def test_the_new_date_is_never_only_among_the_changed_ones(case):
    """The newer to-do has no date of its own (only the link has), or someone gives yet another
    date for the replaced one: the older item stays, with the date that counts."""
    env, cid, send = case
    new = "证据目录提前交"
    later = _later(env, cid, "律师：证据目录提前到四月二十八号之前交。\n客户：好的，我知道了。\n",
                   _fact("deadline_todo", new, "证据目录提前到四月二十八号之前交"))
    assert later(EVIDENCE, new, kind="full", withdrawal="提前到四月二十八号", new_date="2026-04-28") == {"supersedes": 1}
    o = env.get(cid, "open-items")
    assert [(i["text"], i["act_by"]) for i in o["items"]][0] == (EVIDENCE, "2026-04-28") and o["changed_items"] == []


def test_a_change_to_part_without_a_date_leaves_the_deadline_where_it_was(case):
    env, cid, send = case
    new = "答辩状律师自己写"
    later = _later(env, cid, "律师：答辩状我自己来写，你不用管。\n客户：好的，我知道了。\n",
                   _fact("deadline_todo", new, "答辩状我自己来写"))
    assert later(EVIDENCE, new, kind="part", still="证据目录照旧5月10日前交") == {"amends": 1}
    o = env.get(cid, "open-items")
    assert (EVIDENCE, "2026-05-10") in [(i["text"], i["act_by"]) for i in o["items"]] and o["changed_items"] == []


def test_a_to_do_without_a_date_cannot_take_a_dated_deadline_off_the_list(case):
    env, cid, send = case
    new = "提前准备好合同原件"
    later = _later(env, cid, "律师：请你提前准备好合同原件。\n客户：好的，我知道了。\n",
                   _fact("deadline_todo", new, "请你提前准备好合同原件"))
    assert later(EVIDENCE, new, kind="full", withdrawal="提前准备好合同原件") == {"supersedes": 1}
    items = {i["text"]: i for i in env.get(cid, "open-items")["items"]}
    assert set(items) == {HEARING, EVIDENCE, new} and items[EVIDENCE]["date_alert"] == "unknown"
    assert items[EVIDENCE]["act_by"] == "2026-05-10"                # the old date counts until a new one is known


def test_a_replaced_deadline_that_is_disputed_again_comes_back(case):
    env, cid, send = case
    new = "开庭改到7月1日"
    later = _later(env, cid, "律师：开庭改到2026-07-01了。\n客户：好的，我知道了。\n",
                   _fact("deadline_todo", new, "开庭改到2026-07-01了", "2026-07-01"))
    whole = {"kind": "full", "withdrawal": "开庭改到2026-07-01"}
    assert later(HEARING, new, **whole) == {"supersedes": 1}
    assert [i["text"] for i in env.get(cid, "open-items")["items"]] == [EVIDENCE, new]             # control
    assert later(HEARING, new, also=(HEARING, MOVED, EARLIER[2]), **whole) == {"supersedes": 1, "disputed": 1}
    o = env.get(cid, "open-items")
    assert (o["items"][0]["text"], o["items"][0]["act_by"], o["items"][0]["date_alert"]) == (HEARING, "2026-05-28", "earlier")
    assert [c["new"]["text"] for c in o["to_confirm"]] == [MOVED]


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
    assert (r.json()["relation"], r.json()["old_status"], r.json()["new_status"]) == ("rejected", "open", "active")
    o = env.get(cid, "open-items")
    assert o["to_confirm"] == [] and [(i["text"], i["date_alert"], i["act_by"]) for i in o["items"]] == [
        (EVIDENCE, None, "2026-05-10"), (HEARING, None, "2026-06-20")]
    note = _by_text(env, cid)[MOVED]["changes"][0]                  # the newer one says it was not adopted, and by whom
    assert (note["text"], note["relation"], note["decided_by"], note["decided_words"]) == (HEARING, "rejected", "林律师", "没有改")


def test_a_decision_is_about_one_pair_only(case):
    """One client statement about two deadlines: rejecting the second leaves the first confirmed."""
    env, cid, send = case
    send(EARLIER, (EVIDENCE, MOVED, {"kind": "full", "new_date": "2026-05-28"}))
    link = {c["old_text"]: c["new"]["link_id"] for c in env.get(cid, "open-items")["to_confirm"]}
    assert set(link) == {HEARING, EVIDENCE}
    assert _decide(env, cid, link[HEARING], "confirm").status_code == 200
    before = next(i for i in env.get(cid, "open-items")["items"] if i["text"] == HEARING)
    assert _decide(env, cid, link[EVIDENCE], "reject").status_code == 200
    items = {i["text"]: i for i in env.get(cid, "open-items")["items"]}
    assert (items[HEARING]["status"], items[HEARING]["act_by"]) == (before["status"], before["act_by"]) == ("superseded", "2026-05-28")
    assert (items[EVIDENCE]["status"], items[EVIDENCE]["act_by"]) == ("open", "2026-05-10")


def test_a_rejected_to_do_keeps_its_own_date_on_the_list(case):
    env, cid, send = case
    new = "证据目录不用交，上诉5月6日到期"
    later = _later(env, cid, "客户：听说证据目录不用交了，上诉2026-05-06到期。\n律师：我去问一下再说。\n",
                   _fact("deadline_todo", new, "证据目录不用交了，上诉2026-05-06到期", "2026-05-06"))
    assert later(EVIDENCE, new, kind="full") == {"disputed": 1}
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    assert _decide(env, cid, link, "reject").status_code == 200
    assert [(i["text"], i["act_by"]) for i in env.get(cid, "open-items")["items"]][:2] == [(new, "2026-05-06"), (EVIDENCE, "2026-05-10")]


def test_confirming_a_change_to_part_does_not_make_the_date_later(case):
    env, cid, send = case
    send((EVIDENCE, MOVED, {"kind": "part", "still": "合同原件还是5月10日", "new_date": "2026-05-28"}))
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    assert _decide(env, cid, link, "confirm").json()["relation"] == "amends"
    item = env.get(cid, "open-items")["items"][0]
    assert (item["text"], item["act_by"], item["changed_by"][0]["new_date"]) == (EVIDENCE, "2026-05-10", "2026-05-28")


def test_an_unrelated_statement_cannot_retire_a_deadline(case):
    """The lawyer asks for the original contract; the model says that replaces the evidence deadline."""
    env, cid, send = case
    new = "8月1日前寄合同原件"
    later = _later(env, cid, "律师：合同原件请在2026-08-01之前寄给我。\n客户：好的，我知道了。\n",
                   _fact("deadline_todo", new, "合同原件请在2026-08-01之前寄给我", "2026-08-01"))
    for words in (None, "合同", "合同原件请在", "改到2026-08-01"):       # none, a noun, no word of change, not in the quote
        assert later(EVIDENCE, new, kind="full", withdrawal=words) == {"unsure": 1}
        items = [(i["text"], i["act_by"]) for i in env.get(cid, "open-items")["items"]]
        assert (EVIDENCE, "2026-05-10") in items and (new, "2026-08-01") in items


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
    for words in (None, "", "合同", "对方收到了通知", "我收回上次的意见", 5):   # a noun, no word of change, not in this quote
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


# ─── coming_events: dated things ahead that are not to-dos ───────────────────
SAID, SUMMONS = "客户记得8月20日开庭", "传票写明8月27日开庭"
DINNER, TRIP = "客户8月27日请家人吃饭", "客户1月2日去过苏州"


@pytest.fixture
def events(env):
    """Talk 1 (10 January): a hearing as the client remembers it, something already over, a dinner,
    a to-do on the day of the hearing. Talk 2 (5 March): the lawyer reads the summons."""
    cid = env.client()
    f = lambda t, x, q, d: {**_fact(t, x, q), "event_date": d}
    s1 = env.add(cid, "客户：我记得开庭是八月二十号。\n客户：我一月二号去过苏州。\n客户：八月二十七号我请屋里人吃饭。\n"
                      "律师：证据目录2026-08-27之前交。\n", A_TIME)["session_id"]
    s2 = env.add(cid, "律师：传票上写的是八月二十七号下午开庭。\n客户：好的，我晓得了。\n", B_TIME)["session_id"]
    p1 = [f("client_statement", SAID, "我记得开庭是八月二十号", "2026-08-20"),
          f("client_statement", TRIP, "我一月二号去过苏州", "2026-01-02"),
          f("client_statement", DINNER, "八月二十七号我请屋里人吃饭", "2026-08-27"),
          _fact("deadline_todo", EVIDENCE, "证据目录2026-08-27之前交", "2026-08-27")]
    p2 = [f("document", SUMMONS, "传票上写的是八月二十七号下午开庭", "2026-08-27")]
    r = env.submit(cid, {s: json.dumps({"facts": p}, ensure_ascii=False) for s, p in ((s1, p1), (s2, p2))})
    assert r.status_code == 200 and r.json()["kept"] == 5, r.text
    inp = env.get(cid, "links-input")
    n = _numbers(inp)

    def send(*pairs):
        r = _send(env, cid, inp, [{"old": n[o], "new": n[w], **kw} for o, w, kw in pairs])
        assert r.status_code == 200, r.text
        return r.json()["by_relation"]
    return env, cid, send


def _coming(env, cid):
    return [(e["text"], e["when"], e["unverified"]) for e in env.get(cid, "open-items")["coming_events"]]


def test_a_hearing_stored_as_a_document_is_listed_apart_from_the_deadlines(events):
    env, cid, send = events
    assert send() == {}
    o = env.get(cid, "open-items")
    # on the same day as a deadline and still listed; what is over (TRIP) and the to-do are not
    assert _coming(env, cid) == [(SAID, "2026-08-20", True), (DINNER, "2026-08-27", True), (SUMMONS, "2026-08-27", False)]
    assert [i["text"] for i in o["items"]] == [EVIDENCE]
    e = o["coming_events"][-1]
    assert e["quote"] == "传票上写的是八月二十七号下午开庭" and e["session_id"] and e["stated_at"].startswith("2026-03-05")


def test_a_replaced_or_moved_date_is_not_a_coming_event(events):
    env, cid, send = events
    dates = {"old_date": "2026-08-20", "new_date": "2026-08-27", "changed": "8月20日 -> 8月27日"}
    assert send((SAID, SUMMONS, {"kind": "part", **dates, "still_holds": "在区法院开庭"})) == {"amends": 1}
    assert [c[0] for c in _coming(env, cid)] == [DINNER, SUMMONS]
    other = {**dates, "old_date": "2026-08-01", "still_holds": "8月20日开庭"}       # another date in it moved: it stays
    assert send((SAID, SUMMONS, {"kind": "part", **other})) == {"amends": 1}
    assert [c[0] for c in _coming(env, cid)] == [SAID, DINNER, SUMMONS]
    link = _by_text(env, cid)[SAID]["changed_by"][0]["link_id"]
    assert _decide(env, cid, link, "confirm", whole=True).json()["old_status"] == "superseded"
    # superseded, but its row leaves only because 27 August is listed for the newer statement
    assert [c[0] for c in _coming(env, cid)] == [DINNER, SUMMONS]


def test_a_date_only_the_link_has_counts_once_it_is_settled(case):
    """A client says the hearing moved (no event_date of its own). Until the lawyer decides it is
    in to_confirm only: a bare date here would look agreed. Confirmed: it is a coming event."""
    env, cid, send = case
    assert send((HEARING, MOVED, {"kind": "full", "changed": "6月20日 -> 7月28日", "old_date": "2026-06-20",
                                  "new_date": "2026-07-28"})) == {"facts": 10, "submitted": 1, "links_total": 1,
                                                                  "by_relation": {"disputed": 1}, "kept_decisions": 0, "dropped": {}}
    o = env.get(cid, "open-items")
    assert o["coming_events"] == [] and [c["new"]["text"] for c in o["to_confirm"]] == [MOVED]
    assert _decide(env, cid, o["to_confirm"][0]["new"]["link_id"], "confirm").status_code == 200
    e, = env.get(cid, "open-items")["coming_events"]
    assert (e["text"], e["when"], e["unverified"]) == (MOVED, "2026-07-28", True)
    assert e["changes"][0]["decided_by"] == "林律师"


def _one_talk_later(env, cid, text, *facts):
    """A third talk with several facts. Returns send(*pairs) as in the fixtures."""
    sid = env.add(cid, text, "2026-04-01T09:00:00+00:00")["session_id"]
    r = env.submit(cid, {sid: json.dumps({"facts": list(facts)}, ensure_ascii=False)})
    assert r.status_code == 200 and r.json()["kept"] == len(facts), r.text
    inp = env.get(cid, "links-input")
    n = _numbers(inp)

    def send(*pairs):
        r = _send(env, cid, inp, [{"old": n[o], "new": n[w], **kw} for o, w, kw in pairs])
        assert r.status_code == 200, r.text
        return r.json()["by_relation"]
    return send


def _rows(env, cid):
    return [(e["text"], e["when"], e["new_date_unknown"]) for e in env.get(cid, "open-items")["coming_events"]]


def _moved(new, old="2026-08-27", kind="full", **kw):
    return {"kind": kind, "changed": "x", "old_date": old, "new_date": new, **kw}


# The cases of Fermat's review of #47: a changed date must never be on no list at all.
def test_the_hearing_moved_but_nobody_said_to_when(events):
    env, cid, _ = events
    off = "开庭延期，日期另行通知"
    send = _one_talk_later(env, cid, "律师：开庭延期了，日期另行通知。\n客户：好的，我晓得了。\n",
                           _fact("lawyer_opinion", off, "开庭延期了，日期另行通知"))
    assert send((SUMMONS, off, _moved(None))) == {"supersedes": 1}
    assert _rows(env, cid) == [(SAID, "2026-08-20", False), (DINNER, "2026-08-27", False), (SUMMONS, "2026-08-27", True)]
    # moved twice, the second time without a day: the last known day stays, the first does not
    assert send((SAID, SUMMONS, _moved("2026-08-27", "2026-08-20")), (SUMMONS, off, _moved(None))) == {"supersedes": 2}
    assert _rows(env, cid) == [(DINNER, "2026-08-27", False), (SUMMONS, "2026-08-27", True)]


def test_the_new_date_sits_in_a_to_do_without_a_date(events):
    env, cid, _ = events
    go = "准时去区法院开庭"
    send = _one_talk_later(env, cid, "律师：开庭改到九月三号，准时去区法院。\n客户：好的，我晓得了。\n",
                           _fact("deadline_todo", go, "开庭改到九月三号，准时去区法院"))
    assert {i["text"]: i["act_by"] for i in env.get(cid, "open-items")["items"]}[go] is None        # control
    assert send((SUMMONS, go, _moved("2026-09-03"))) == {"supersedes": 1}
    assert {i["text"]: i["act_by"] for i in env.get(cid, "open-items")["items"]}[go] == "2026-09-03"
    assert SUMMONS not in [r[0] for r in _rows(env, cid)]


def test_one_sentence_moves_two_dates(events):
    env, cid, _ = events
    both = "开庭改到9月3日，请客改到8月10日"
    send = _one_talk_later(env, cid, "客户：开庭改到九月三号，请客改到八月十号。\n律师：好的，我知道了。\n",
                           {**_fact("client_statement", both, "开庭改到九月三号，请客改到八月十号"), "event_date": "2026-04-01"})
    assert send((SAID, both, _moved("2026-09-03", "2026-08-20")), (DINNER, both, _moved("2026-08-10"))) == {"supersedes": 2}
    assert _rows(env, cid) == [(both, "2026-08-10", False), (SUMMONS, "2026-08-27", False), (both, "2026-09-03", False)]


@pytest.mark.parametrize("event_date", ["2026-04-01", "2026-09-03", None])       # the day of the call, the new day, none
def test_what_the_client_heard_waits_for_the_lawyer_whatever_the_event_date(events, event_date):
    env, cid, _ = events
    heard = "法院来电，开庭改到9月3日"
    send = _one_talk_later(env, cid, "客户：法院打电话来，开庭改到九月三号。\n律师：我去核实一下。\n",
                           {**_fact("client_statement", heard, "法院打电话来，开庭改到九月三号"), "event_date": event_date})
    assert send((SUMMONS, heard, _moved("2026-09-03"))) == {"disputed": 1}
    listed = lambda: [r for r in _rows(env, cid) if r[0] in (SUMMONS, heard)]
    old, new = (SUMMONS, "2026-08-27", False), (heard, "2026-09-03", False)
    assert listed() == [old]
    link = env.get(cid, "open-items")["to_confirm"][0]["new"]["link_id"]
    assert _decide(env, cid, link, "reject").status_code == 200 and listed() == [old]
    assert _decide(env, cid, link, "confirm").status_code == 200 and listed() == [new]
    assert _decide(env, cid, link, "reopen").status_code == 200 and listed() == [old]


@pytest.mark.parametrize("due", [None, "2026-08-27"])
def test_a_to_do_keeps_its_settled_date_while_a_later_one_waits(events, due):
    env, cid, _ = events
    go, heard = "准时去区法院开庭", "听说开庭改到9月3日"
    send = _one_talk_later(env, cid, "律师：开庭是八月二十七号，准时去区法院。\n客户：我听说开庭改到九月三号。\n",
                           {**_fact("deadline_todo", go, "开庭是八月二十七号，准时去区法院"), "due_date": due},
                           _fact("client_statement", heard, "我听说开庭改到九月三号"))
    assert send((SAID, go, _moved("2026-08-27", "2026-08-20")), (go, heard, _moved("2026-09-03"))) == {"supersedes": 1, "disputed": 1}
    assert {i["text"]: i["act_by"] for i in env.get(cid, "open-items")["items"]}[go] == "2026-08-27"
    assert SAID not in [r[0] for r in _rows(env, cid)]


def test_a_dated_to_do_that_also_moves_the_hearing(events):
    env, cid, _ = events
    both = "8月15日前交材料，开庭改到9月3日"
    send = _one_talk_later(env, cid, "律师：八月十五号前交材料，开庭改到九月三号。\n客户：好的，我晓得了。\n",
                           {**_fact("deadline_todo", both, "八月十五号前交材料，开庭改到九月三号"), "due_date": "2026-08-15"})
    assert send((SUMMONS, both, _moved("2026-09-03"))) == {"supersedes": 1}
    assert {i["text"]: i["act_by"] for i in env.get(cid, "open-items")["items"]}[both] == "2026-08-15"
    rows = _rows(env, cid)
    assert (both, "2026-09-03", False) in rows and SUMMONS not in [r[0] for r in rows]


@pytest.mark.parametrize("kind", ["part", "full"])
def test_the_hearing_a_dated_to_do_moved_moves_again(events, kind):
    env, cid, _ = events
    both, last = "8月15日前交材料，开庭改到9月3日", "开庭改到9月9日"
    send = _one_talk_later(env, cid, "律师：八月十五号前交材料，开庭改到九月三号。\n客户：好的，我晓得了。\n律师：不对，开庭改到九月九号。\n",
                           {**_fact("deadline_todo", both, "八月十五号前交材料，开庭改到九月三号"), "due_date": "2026-08-15"},
                           _fact("document", last, "不对，开庭改到九月九号"))
    sent = send((SUMMONS, both, _moved("2026-09-03")), (both, last, _moved(
        "2026-09-09", "2026-09-03", kind, withdrawal="不对，开庭改到九月九号", still="8月15日前交材料" if kind == "part" else None)))
    assert sent == ({"supersedes": 1, "amends": 1} if kind == "part" else {"supersedes": 2})
    assert {i["text"]: i["act_by"] for i in env.get(cid, "open-items")["items"]}[both] == "2026-08-15"
    assert [r for r in _rows(env, cid) if r[0] in (SUMMONS, both, last)] == [(last, "2026-09-09", False)]


def test_a_date_settled_for_one_statement_and_waiting_for_another(events):
    env, cid, _ = events
    heard = "法院来电，开庭改到9月3日"
    send = _one_talk_later(env, cid, "客户：法院打电话来，开庭改到九月三号。\n律师：我去核实一下。\n",
                           {**_fact("client_statement", heard, "法院打电话来，开庭改到九月三号"), "event_date": "2026-09-03"})
    assert send((SAID, heard, _moved("2026-09-03", "2026-08-20")), (SUMMONS, heard, _moved("2026-09-03"))) == {"supersedes": 1, "disputed": 1}
    listed = lambda: [r for r in _rows(env, cid) if r[0] != DINNER]
    waiting = [(SAID, "2026-08-20", True), (SUMMONS, "2026-08-27", False)]
    assert listed() == waiting
    link = {c["relation"]: c["link_id"] for c in _by_text(env, cid)[heard]["changes"]}
    assert _decide(env, cid, link["disputed"], "reject").status_code == 200 and listed() == waiting
    # the lawyer's yes counts, also when they say no to the other link: else the date is on no list
    assert _decide(env, cid, link["disputed"], "confirm").status_code == 200 and listed() == [(heard, "2026-09-03", False)]
    assert _decide(env, cid, link["supersedes"], "reject").status_code == 200
    assert listed() == [(SAID, "2026-08-20", False), (heard, "2026-09-03", False)]


def test_a_replacement_that_names_one_of_two_dates_leaves_the_other(events):
    env, cid, _ = events
    both, last = "开庭改到9月3日，请客改到8月10日", "开庭再改到9月9日"
    send = _one_talk_later(env, cid, "律师：开庭改到九月三号，请客改到八月十号。\n客户：好的，我晓得了。\n律师：不对，开庭改到九月九号。\n",
                           _fact("document", both, "开庭改到九月三号，请客改到八月十号"),
                           _fact("document", last, "不对，开庭改到九月九号"))
    assert send((SUMMONS, both, _moved("2026-09-03")), (DINNER, both, _moved("2026-08-10")),
                (both, last, _moved("2026-09-09", "2026-09-03", withdrawal="不对，开庭改到九月九号"))) == {"supersedes": 3}
    assert [r for r in _rows(env, cid) if r[0] != SAID] == [(both, "2026-08-10", True), (last, "2026-09-09", False)]


def test_an_unsure_date_stays_since_no_other_list_has_it(events):
    env, cid, _ = events
    note = "律师记得开庭是9月3日"
    send = _one_talk_later(env, cid, "律师：我记得开庭好像是九月三号。\n客户：好的，我晓得了。\n",
                           {**_fact("lawyer_opinion", note, "我记得开庭好像是九月三号"), "event_date": "2026-09-03"})
    assert send((SUMMONS, note, _moved("2026-09-03", kind="?"))) == {"unsure": 1}
    assert {(SUMMONS, "2026-08-27", False), (note, "2026-09-03", False)} <= set(_rows(env, cid))


@pytest.mark.parametrize("words, says", [("是弗是八月二十号", False), ("是不是八月二十号", False), ("请勿再拖延了", False),
    
    ("期限是八月十号，弗是八月十四号", True), ("期限是八月十号，不是八月十四号", True), ("八月三十一号那个就弗算了", True),
    ("十四号那个勿算了", True), ("期限是八月十号", False), ("期限弗晓得", False)])
def test_words_of_change_in_shanghainese_count_like_in_mandarin(words, says):
    assert ex._says_it_changes(words, f"现在{words}。") is says
    assert not ex._says_it_changes(words, "另外一句话")            # it must be in the quote


@pytest.mark.parametrize("by", ["deadline_todo", "document"])
@pytest.mark.parametrize("kind", ["full", "part"])
def test_a_deadline_moved_twice_never_shows_the_date_in_between(events, by, kind):
    """14 August gave way to 10 August: whoever still reads the 14th is late."""
    env, cid, _ = events
    quotes = ["签约的期限是六月三十号", "更正一下，签约期限改到八月十四号", "不对，签约期限改到八月十号"]
    texts, dates = ["6月30日前签约", "签约改到8月14日前", "签约改到8月10日前"], ["2026-06-30", "2026-08-14", "2026-08-10"]
    send = _one_talk_later(env, cid, "".join(f"律师：{q}。\n客户：好的，我晓得了。\n" for q in quotes), *(
        {**_fact(t, x, q), "due_date": d if t == "deadline_todo" else None}
        for t, x, q, d in zip(["deadline_todo", by, by], texts, quotes, dates)))
    # the second change says so only of the statement in between, as in the live data
    assert send((texts[0], texts[1], _moved(dates[1], dates[0], withdrawal=quotes[1])),
                (texts[1], texts[2], _moved(dates[2], dates[1], kind, withdrawal=quotes[2]))) == (
                    {"supersedes": 2} if kind == "full" else {"supersedes": 1, "amends": 1})
    o = env.get(cid, "open-items")
    act_by = {i["text"]: i["act_by"] for i in o["items"] if i["text"] in texts}
    off = {i["text"] for i in o["changed_items"]}
    if by == "document":
        assert act_by == {texts[0]: dates[2]} and not off
        assert [r for r in _rows(env, cid) if r[0] in texts] == [(texts[2], dates[2], False)]
    elif kind == "full":
        assert act_by == {texts[2]: dates[2]} and off == set(texts[:2])
    else:                                                     # partly changed: it stays, with the earlier date
        assert set(act_by.values()) == {dates[2]} and texts[2] in act_by


def test_a_change_of_the_hearing_does_not_take_the_deadline_beside_it_off_the_list(events):
    """The model calls it a full replacement, but the date it names is the hearing's."""
    env, cid, _ = events
    quotes = ["材料八月二十号前交", "更正一下，材料八月十五号前交，开庭改到八月二十七号", "不对，开庭改到九月三号，你准备一下"]
    texts = ["8月20日前交材料", "8月15日前交材料，开庭改到8月27日", "准备9月3日开庭"]
    dates = ["2026-08-20", "2026-08-15", "2026-09-03"]
    send = _one_talk_later(env, cid, "".join(f"律师：{q}。\n客户：好的，我晓得了。\n" for q in quotes), *(
        {**_fact("deadline_todo", x, q), "due_date": d} for x, q, d in zip(texts, quotes, dates)))
    assert send((texts[0], texts[1], _moved(dates[1], dates[0], withdrawal=quotes[1])),
                (texts[1], texts[2], _moved(dates[2], "2026-08-27", withdrawal=quotes[2]))) == {"supersedes": 2}
    act_by = {i["text"]: i["act_by"] for i in env.get(cid, "open-items")["items"] if i["text"] in texts}
    assert act_by[texts[1]] == dates[1] and act_by[texts[2]] == dates[2]
