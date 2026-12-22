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
                              ["1", 2], [True, 2], [n[OLD], n[NEW]], [n[OLD], n[NEW]]])
    assert r.json()["dropped"] == {"not_newer": 2, "client_vs_lawyer": 2, "unknown_number": 2,
                                   "malformed": 2, "duplicate": 1}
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
    assert r["links_total"] == 0 and r["dropped"] == {"client_vs_lawyer": 1}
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
