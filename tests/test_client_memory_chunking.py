"""Client memory chunking: turn detection and exact offsets into the original text."""
import pytest

from app.memory.chunking import find_turns, split_session

TURNS_ZH = (
    "会谈记录 2026-11-03\n"
    "律师：王女士您好，今天谈方案B。\n"
    "王女士：我不同意方案B，租金太高。\n"
    "律师：  那方案A呢？  \n"
    "王女士：方案A可以考虑。\n"
)

TURNS_EN = (
    "Lawyer Wang: Good morning.\n"
    "Client: I want to talk about the lease.\n"
    "\n"
    "Lawyer Wang: Go ahead.\n"
)


def _assert_offsets(text, chunks):
    assert chunks, "no chunks produced"
    for c in chunks:
        assert c.text == text[c.start:c.end]
        assert c.text == c.text.strip(), "chunk carries leading/trailing whitespace"
        assert c.text


class TestTurns:
    def test_chinese_turns_one_chunk_per_turn_plus_preamble(self):
        chunks = split_session(TURNS_ZH, chunk_size=1000, chunk_overlap=100)
        _assert_offsets(TURNS_ZH, chunks)
        assert [c.speaker for c in chunks] == [None, "律师", "王女士", "律师", "王女士"]
        assert chunks[0].text == "会谈记录 2026-11-03"
        assert chunks[2].text == "王女士：我不同意方案B，租金太高。"

    def test_english_turns_with_spaces_in_label(self):
        chunks = split_session(TURNS_EN, chunk_size=1000, chunk_overlap=100)
        _assert_offsets(TURNS_EN, chunks)
        assert [c.speaker for c in chunks] == ["Lawyer Wang", "Client", "Lawyer Wang"]

    def test_single_colon_line_is_not_turns(self):
        # Control for MIN_TURNS: one "注意：" line must not turn prose into turns.
        text = "注意：本条款自签署之日起生效。双方应当遵守。"
        chunks = split_session(text, chunk_size=1000, chunk_overlap=100)
        assert len(chunks) == 1 and chunks[0].speaker is None

    def test_clock_times_are_not_speakers(self):
        text = "10:30 会谈开始\n11:45 会谈结束\n"
        assert find_turns(text) == []

    def test_long_turn_is_split_and_keeps_speaker(self):
        long = "王女士：" + "我们家的房子在静安区。" * 40 + "\n律师：明白。\n"
        chunks = split_session(long, chunk_size=120, chunk_overlap=20)
        _assert_offsets(long, chunks)
        wang = [c for c in chunks if c.speaker == "王女士"]
        assert len(wang) >= 3
        assert all(len(c.text) <= 120 for c in chunks)
        # consecutive pieces of the same turn overlap or touch; nothing is skipped
        for a, b in zip(wang, wang[1:]):
            assert b.start <= a.end
        assert wang[0].start == 0 and wang[-1].end == long.index("\n律师")


class TestNoTurns:
    @pytest.mark.parametrize("size,overlap", [(50, 10), (200, 40), (1000, 200), (7, 3)])
    def test_windows_cover_text_with_exact_offsets(self, size, overlap):
        text = ("第一段。客户说房子是父亲留下的。\n\n Second paragraph, plain prose! "
                "第三段：（没有说话人）。" * 6)
        chunks = split_session(text, chunk_size=size, chunk_overlap=overlap)
        _assert_offsets(text, chunks)
        assert all(len(c.text) <= size for c in chunks)
        covered = set()
        for c in chunks:
            covered.update(range(c.start, c.end))
        missing = [i for i in range(len(text)) if i not in covered and not text[i].isspace()]
        assert missing == []

    def test_whitespace_only_gives_no_chunks(self):
        assert split_session(" \n\t  ", 100, 10) == []

    def test_astral_characters_offsets_are_code_points(self):
        text = "客户😀说：同意。" * 30
        chunks = split_session(text, chunk_size=25, chunk_overlap=5)
        _assert_offsets(text, chunks)
