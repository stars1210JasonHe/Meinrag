"""Client memory P2 rules, as pure functions: the quote check, speaker attribution,
the supersession plan, the extractors (no network), and the no-default-model rule.

Every refusal test has a control: the same input with only the refused property
changed is accepted, so a test cannot pass because everything is refused."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from app.memory import extraction as ex
from app.memory.extraction import (
    CandidateFact, ExtractionOutput, FactRef, SessionInput, SupersessionForbidden,
)

LAWYER = ["律师", "lawyer"]
ASSIST = ["助手", "assistant"]
T0 = datetime(2026, 1, 10, 9, 0, tzinfo=timezone.utc)


def sess(text, source_type="client_conversation", occurred_at=T0, sid="s" * 32):
    return SessionInput(sid, text, source_type, occurred_at, ex.turn_spans(text))


def validate(s, *cands, min_chars=8):
    return ex.validate_candidates(s, ExtractionOutput(list(cands)), min_quote_chars=min_chars,
                                  lawyer_labels=LAWYER, assistant_labels=ASSIST)


CONV = "客户：关于方案B，我不同意这个价格，太高了。\n律师：我建议先申请行政复议，期限是2026-02-01之前。\n"


# ─── quote check ─────────────────────────────────────────────────────────────
class TestQuoteCheck:
    def test_exact_substring_kept_with_offsets_into_the_original(self):
        r = validate(sess(CONV), CandidateFact("client_statement", "不同意价格", "我不同意这个价格，太高了"))
        assert r.dropped == {} and len(r.kept) == 1
        f = r.kept[0]
        assert CONV[f.quote_start:f.quote_end] == f.quote == "我不同意这个价格，太高了"

    def test_whitespace_and_crlf_are_the_only_normalisation(self):
        text = "客户：我不同意\r\n  这个价格，\t太高了。\n律师：好。\n"
        r = validate(sess(text), CandidateFact("client_statement", "x", "我不同意 这个价格， 太高了"))
        assert len(r.kept) == 1, r.dropped
        f = r.kept[0]
        # stored quote is the ORIGINAL slice (with its CR/LF/tab), offsets index it
        assert text[f.quote_start:f.quote_end] == f.quote
        assert "\r\n" in f.quote and ex.normalise_ws(f.quote)[0] == "我不同意 这个价格， 太高了"

    @pytest.mark.parametrize("quote", [
        "我不同意这个價格，太高了",        # traditional character: no NFKC/variant folding
        "我不同意这个价格,太高了",         # ASCII comma for a full-width one: no NFKC
        "我不同意这个价格，太贵了",        # paraphrase
    ])
    def test_anything_but_whitespace_differs_is_not_found(self, quote):
        r = validate(sess(CONV), CandidateFact("client_statement", "x", quote))
        assert r.kept == [] and r.dropped == {"quote_not_found": 1}
        assert r.dropped_by_quote_check == 1

    def test_too_short(self):
        r = validate(sess(CONV), CandidateFact("client_statement", "x", "不同意"))
        assert r.dropped == {"quote_too_short": 1}
        # control: min_chars is the only reason
        assert len(validate(sess(CONV), CandidateFact("client_statement", "x", "不同意"), min_chars=3).kept) == 1

    def test_ambiguous_quote_is_dropped_and_a_longer_one_is_kept(self):
        text = "客户：我同意签合同，我同意签合同吗？不。\n律师：好。\n"
        r = validate(sess(text), CandidateFact("client_statement", "x", "我同意签合同"), min_chars=4)
        assert r.dropped == {"quote_ambiguous": 1}
        r2 = validate(sess(text), CandidateFact("client_statement", "x", "我同意签合同吗"), min_chars=4)
        assert len(r2.kept) == 1

    def test_counts_every_drop_and_keeps_the_rest(self):
        r = validate(sess(CONV),
                     CandidateFact("client_statement", "ok", "我不同意这个价格，太高了"),
                     CandidateFact("client_statement", "bad1", "我从来没有去过上海的那套房子"),
                     CandidateFact("client_statement", "bad2", "太高"),
                     CandidateFact("opinion", "bad3", "我不同意这个价格，太高了"))
        assert len(r.kept) == 1
        assert r.dropped == {"quote_not_found": 1, "quote_too_short": 1, "invalid_type": 1}
        assert r.dropped_by_quote_check == 2 and r.candidates == 4

    def test_read_time_recheck(self):
        assert ex.quote_still_valid("abcdef", "bcd", 1, 4)
        assert not ex.quote_still_valid("abcdef", "bcd", 2, 5)
        assert not ex.quote_still_valid("abc", "abc", 0, 9)


# ─── speaker attribution ─────────────────────────────────────────────────────
class TestSpeaker:
    def test_role_from_turn_label(self):
        r = validate(sess(CONV),
                     CandidateFact("client_statement", "c", "我不同意这个价格，太高了"),
                     CandidateFact("lawyer_opinion", "l", "我建议先申请行政复议"))
        assert [(f.speaker, f.speaker_role) for f in r.kept] == [("客户", "client"), ("律师", "lawyer")]

    def test_client_statement_from_a_lawyer_turn_is_refused(self):
        r = validate(sess(CONV), CandidateFact("client_statement", "x", "我建议先申请行政复议"))
        assert r.dropped == {"role_not_allowed": 1}
        # control: the same quote as a lawyer opinion is kept
        assert len(validate(sess(CONV), CandidateFact("lawyer_opinion", "x", "我建议先申请行政复议")).kept) == 1

    def test_lawyer_opinion_from_a_client_turn_is_refused(self):
        r = validate(sess(CONV), CandidateFact("lawyer_opinion", "x", "我不同意这个价格，太高了"))
        assert r.dropped == {"role_not_allowed": 1}

    @pytest.mark.parametrize("source_type", ["lawyer_message", "assistant_reply", "manual_note"])
    def test_client_statement_needs_a_client_conversation(self, source_type):
        # The turn label says 客户, but the session is not a client conversation.
        r = validate(sess(CONV, source_type=source_type),
                     CandidateFact("client_statement", "x", "我不同意这个价格，太高了"))
        assert r.dropped == {"role_not_allowed": 1}

    def test_unlabelled_lawyer_message_is_the_lawyer_and_never_the_client(self):
        text = "王女士您好，经研究，我建议先申请行政复议，请尽快准备材料。"
        s = sess(text, source_type="lawyer_message")
        assert s.turns == ()
        r = validate(s, CandidateFact("lawyer_opinion", "x", "我建议先申请行政复议"))
        assert [(f.speaker, f.speaker_role) for f in r.kept] == [(None, "lawyer")]
        assert validate(s, CandidateFact("client_statement", "x", "我建议先申请行政复议")).dropped \
            == {"role_not_allowed": 1}

    def test_unlabelled_client_conversation_is_not_assumed_to_be_the_client(self):
        text = "关于方案B，我不同意这个价格，太高了。"
        r = validate(sess(text), CandidateFact("client_statement", "x", "我不同意这个价格，太高了"))
        assert r.dropped == {"role_not_allowed": 1}
        # control: a document fact from the same text is allowed (any role)
        assert len(validate(sess(text), CandidateFact("document", "x", "我不同意这个价格，太高了")).kept) == 1

    def test_named_speaker_must_match_the_turn(self):
        r = validate(sess(CONV), CandidateFact("client_statement", "x", "我不同意这个价格，太高了", speaker="律师"))
        assert r.dropped == {"speaker_mismatch": 1}
        assert len(validate(sess(CONV), CandidateFact("client_statement", "x", "我不同意这个价格，太高了",
                                                      speaker="客户")).kept) == 1

    def test_quote_across_two_turns_is_dropped(self):
        r = validate(sess(CONV), CandidateFact("document", "x", "太高了。 律师：我建议"))
        assert r.dropped == {"quote_spans_turns": 1}

    def test_assistant_label(self):
        text = "客户：材料我下周给你。\n助手：已记录，2026-02-03前提交。\n"
        r = validate(sess(text), CandidateFact("lawyer_opinion", "x", "已记录，2026-02-03前提交"),
                     CandidateFact("deadline_todo", "x", "已记录，2026-02-03前提交", due_date=date(2026, 2, 3)))
        assert r.dropped == {"role_not_allowed": 1}
        assert [(f.fact_type, f.speaker_role, f.due_date) for f in r.kept] == \
            [("deadline_todo", "assistant", date(2026, 2, 3))]


class TestEntitiesAndFields:
    def test_entities_must_be_written_in_the_session(self):
        r = validate(sess(CONV), CandidateFact("client_statement", "x", "我不同意这个价格，太高了",
                                               entities=("方案B", "张三")))
        assert [e.name for e in r.kept[0].entities] == ["方案B"] and r.entities_dropped == 1
        e = r.kept[0].entities[0]
        assert CONV[e.start:e.end] == "方案B"

    def test_stated_at_is_the_session_time_and_due_date_only_on_todos(self):
        r = validate(sess(CONV), CandidateFact("client_statement", "x", "我不同意这个价格，太高了",
                                               due_date=date(2030, 1, 1)))
        f = r.kept[0]
        assert f.stated_at == T0 and f.due_date is None


# ─── supersession ────────────────────────────────────────────────────────────
def ref(fid, t, *, ftype="client_statement", role="client", subject="plan b", exclusive=True,
        sid=None, pos=0):
    return FactRef(fid, sid or f"s-{fid}", ftype, role, subject, exclusive, t, pos)


D1, D2, D3 = T0, T0 + timedelta(days=30), T0 + timedelta(days=60)


class TestSupersession:
    def test_newer_supersedes_older_with_a_reason(self):
        links = ex.plan_supersession([ref("a", D1), ref("b", D2)])
        assert [(l.from_fact_id, l.to_fact_id) for l in links] == [("b", "a")]
        assert "2026-02-09" in links[0].reason and "2026-01-10" in links[0].reason

    def test_order_of_input_does_not_matter(self):
        fs = [ref("a", D1), ref("b", D2), ref("c", D3)]
        expect = {("b", "a"), ("c", "b")}
        for perm in (fs, fs[::-1], [fs[1], fs[2], fs[0]]):
            assert {(l.from_fact_id, l.to_fact_id) for l in ex.plan_supersession(perm)} == expect

    def test_out_of_order_ingestion_older_statement_never_supersedes_newer(self):
        # "added later" = later in the list; its stated_at is EARLIER.
        links = ex.plan_supersession([ref("new", D2), ref("old_added_later", D1)])
        assert [(l.from_fact_id, l.to_fact_id) for l in links] == [("new", "old_added_later")]

    def test_client_statement_and_lawyer_opinion_never_link(self):
        links = ex.plan_supersession([ref("c", D1), ref("l", D2, ftype="lawyer_opinion", role="lawyer")])
        assert links == []
        # control: two client statements on the same subject do link
        assert len(ex.plan_supersession([ref("c", D1), ref("c2", D2)])) == 1

    def test_the_last_gate_refuses_client_vs_lawyer_even_if_called_directly(self):
        c, l = ref("c", D1), ref("l", D2, ftype="lawyer_opinion", role="lawyer")
        with pytest.raises(SupersessionForbidden):
            ex.check_supersedes_allowed(l, c)
        with pytest.raises(SupersessionForbidden):
            ex.check_supersedes_allowed(c, l)
        with pytest.raises(SupersessionForbidden):      # same type, other role
            ex.check_supersedes_allowed(ref("x", D2, role="lawyer"), c)
        with pytest.raises(SupersessionForbidden):      # older cannot supersede newer
            ex.check_supersedes_allowed(ref("o", D1), ref("n", D2))
        ex.check_supersedes_allowed(ref("n", D2), ref("o", D1))     # control

    def test_counterexample_both_valid_statements_are_not_linked(self):
        # Same subject, look conflicting, both hold: the extractor marks them non-exclusive.
        links = ex.plan_supersession([ref("pudong", D1, exclusive=False), ref("xuhui", D2, exclusive=False)])
        assert links == []
        # one exclusive, one not: still no link (both must be exclusive)
        assert ex.plan_supersession([ref("a", D1, exclusive=True), ref("b", D2, exclusive=False)]) == []

    def test_different_subjects_do_not_link(self):
        assert ex.plan_supersession([ref("a", D1, subject="price"), ref("b", D2, subject="date")]) == []
        assert ex.plan_supersession([ref("a", D1, subject=None), ref("b", D2, subject=None)]) == []

    def test_same_time_in_two_sessions_is_not_comparable(self):
        assert ex.plan_supersession([ref("a", D1, sid="s1"), ref("b", D1, sid="s2")]) == []
        # same session: later position is newer
        links = ex.plan_supersession([ref("a", D1, sid="s1", pos=5), ref("b", D1, sid="s1", pos=50)])
        assert [(l.from_fact_id, l.to_fact_id) for l in links] == [("b", "a")]

    def test_tie_after_an_older_one_links_both(self):
        links = ex.plan_supersession([ref("o", D1), ref("x", D2, sid="s1"), ref("y", D2, sid="s2")])
        assert {(l.from_fact_id, l.to_fact_id) for l in links} == {("x", "o"), ("y", "o")}

    def test_naive_and_aware_timestamps_compare(self):
        naive = ref("a", D1.replace(tzinfo=None))
        aware = ref("b", D2)
        assert [(l.from_fact_id, l.to_fact_id) for l in ex.plan_supersession([aware, naive])] == [("b", "a")]


# ─── extractors ──────────────────────────────────────────────────────────────
class TestFakeExtractor:
    async def test_rule_mode_is_deterministic_and_quotes_pass(self):
        s = sess(CONV)
        fx = ex.FakeFactExtractor()
        a, b = await fx.extract(s), await fx.extract(s)
        assert a == b
        r = ex.validate_candidates(s, a, min_quote_chars=8, lawyer_labels=LAWYER, assistant_labels=ASSIST)
        types = sorted(f.fact_type for f in r.kept)
        assert types == ["client_statement", "deadline_todo", "lawyer_opinion"], (types, r.dropped)
        todo = next(f for f in r.kept if f.fact_type == "deadline_todo")
        assert todo.due_date == date(2026, 2, 1)

    async def test_script_mode(self):
        c = CandidateFact("document", "d", "我不同意这个价格，太高了")
        fx = ex.FakeFactExtractor(script={"方案B": [c], "NOT-THERE": [c, c]})
        assert (await fx.extract(sess(CONV))).candidates == [c]


class _FakeCompletions:
    def __init__(self, content):
        self.content, self.calls = content, []

    async def create(self, **kw):
        self.calls.append(kw)
        msg = type("M", (), {"content": self.content})
        return type("R", (), {"choices": [type("C", (), {"message": msg})]})


class TestOpenAIExtractor:
    def test_no_model_no_extractor(self):
        with pytest.raises(ex.ExtractionUnavailable):
            ex.OpenAIFactExtractor("  ", "k", 10)

    def test_constructing_makes_no_client(self):
        e = ex.OpenAIFactExtractor("some-model", "k", 10)
        assert e._client is None

    async def test_parses_the_payload_and_sends_the_configured_model(self):
        payload = json.dumps({"facts": [
            {"type": "client_statement", "text": "不同意", "quote": "我不同意这个价格，太高了", "speaker": "客户",
             "due_date": None, "event_date": "2026-01-09", "entities": ["方案B", 3], "subject": "价格",
             "exclusive": True},
            {"type": "lawyer_opinion", "text": "x"},          # no quote -> malformed
            "junk",
        ]}, ensure_ascii=False)
        comp = _FakeCompletions(payload)
        client = type("Cl", (), {"chat": type("Ch", (), {"completions": comp})})
        e = ex.OpenAIFactExtractor("model-under-test", "k", 10, client=client)
        out = await e.extract(sess(CONV))
        assert out.malformed == 2 and len(out.candidates) == 1
        c = out.candidates[0]
        assert (c.event_date, c.entities, c.exclusive, c.subject) == (date(2026, 1, 9), ("方案B",), True, "价格")
        assert comp.calls[0]["model"] == "model-under-test" and comp.calls[0]["temperature"] == 0
        assert CONV in comp.calls[0]["messages"][1]["content"]

    @pytest.mark.parametrize("payload", ["not json", "[]", '{"facts": 3}', ""])
    def test_unparseable_payload_is_counted_not_guessed(self, payload):
        out = ex.parse_openai_payload(payload)
        assert out.candidates == [] and out.malformed == 1


class TestNoDefaultModel:
    def test_settings_refuse_enabled_without_model(self):
        from app.config import Settings
        with pytest.raises(ValueError, match="CLIENT_MEMORY_EXTRACTION_MODEL"):
            Settings(_env_file=None, client_memory_extraction_enabled=True)
        # control: a model makes it valid; disabled needs none
        Settings(_env_file=None, client_memory_extraction_enabled=True, client_memory_extraction_model="m")
        s = Settings(_env_file=None)
        assert s.client_memory_extraction_enabled is False and s.client_memory_extraction_model == ""

    def test_build_extractor_refuses_without_model(self):
        from app.config import Settings
        s = Settings(_env_file=None)
        with pytest.raises(ex.ExtractionUnavailable):
            ex.build_extractor(s)
        s2 = Settings(_env_file=None, client_memory_extraction_model="x", client_memory_extraction_provider="fake")
        assert ex.build_extractor(s2).provider == "fake"
        s3 = Settings(_env_file=None, client_memory_extraction_model="x")
        assert isinstance(ex.build_extractor(s3), ex.OpenAIFactExtractor)
