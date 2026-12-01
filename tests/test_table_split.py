"""Table chunks are capped (2026-12-01: a docx table became one 171,396-char chunk).

Shapes below copy the six oversized production chunks found by a full docstore scan:
many rows with a separator (611 rows, longest row 2,060), a 2-line table with no separator whose
single row is 62,802 chars, and a 4-line table whose longest row is 9,532 chars.
"""
import random

import pytest

from app.services.chunk_utils import split_table_markdown
from app.services.document_processor import DocumentProcessor


def _body_text(parts: list[str], header: str) -> str:
    """Non-whitespace body characters across parts, header prefix removed."""
    out = []
    for p in parts:
        if header:
            assert p.startswith(header + "\n"), "header not repeated"
            p = p[len(header) + 1:]
        out.append(p)
    return "".join("".join(out).split())


def _nows(s: str) -> str:
    return "".join(s.split())


def _table(rows: int, row_len: int, sep: bool = True) -> tuple[str, str, str]:
    header = "| 序号 | 违法行为 | 处罚依据 | 裁量阶次 |"
    if sep:
        header += "\n|---|---|---|---|"
    body = "\n".join(f"| {i} | " + ("违法行为描述，" * row_len)[:row_len] + " | 第十条 | 一般 |" for i in range(rows))
    return header + "\n" + body, header, body


@pytest.mark.parametrize("cap", [500, 1000, 3000])
def test_many_rows_capped_header_repeated_lossless(cap):
    table, header, body = _table(611, 300)
    parts = split_table_markdown(table, cap)
    assert len(parts) > 1
    assert all(len(p) <= cap for p in parts), max(len(p) for p in parts)
    assert _body_text(parts, header) == _nows(body)


def test_rows_kept_whole_when_they_fit():
    # production shape: 611 rows, longest 2,060, cap 3,000 -> no row is cut
    table, header, body = _table(611, 2000)
    parts = split_table_markdown(table, 3000)
    rows = set(body.split("\n"))
    for p in parts:
        for line in p[len(header) + 1:].split("\n"):
            assert line in rows


def test_two_line_table_single_giant_row_is_split():
    # production shape: land law as a 2-line pipe table, no separator, one 62,802-char row
    row = "| " + ("第一条 为了加强土地管理，维护土地的社会主义公有制。" * 3000)[:62800] + " |"
    table = "| 中华人民共和国土地管理法 |\n" + row
    parts = split_table_markdown(table, 3000)
    assert len(parts) >= 21
    assert all(len(p) <= 3000 for p in parts)
    assert _body_text(parts, "| 中华人民共和国土地管理法 |") == _nows(row)


def test_one_long_row_among_short_rows():
    # production shape: 4 lines, one row of 9,532 chars
    header = "| 项目 | 内容 |\n|---|---|"
    long_row = "| 说明 | " + ("条款内容；" * 2000)[:9520] + " |"
    table = f"{header}\n| a | b |\n{long_row}\n| c | d |"
    parts = split_table_markdown(table, 3000)
    assert all(len(p) <= 3000 for p in parts)
    assert _body_text(parts, header) == _nows(f"| a | b |\n{long_row}\n| c | d |")
    assert "| a | b |" in parts[0] and parts[-1].endswith("| c | d |")


def test_header_longer_than_half_budget_not_repeated():
    header = "| " + "很长的表头" * 200 + " |\n|---|"
    table = header + "\n" + "\n".join(f"| r{i} |" for i in range(500))
    parts = split_table_markdown(table, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert _nows("".join(parts)) == _nows(table)


def test_small_table_unchanged_and_zero_cap_disables():
    t = "| A | B |\n|---|---|\n| 1 | 2 |"
    assert split_table_markdown(t, 10000) == [t]
    big, _, _ = _table(50, 300)
    assert split_table_markdown(big, 0) == [big]


def test_random_tables_always_capped_and_lossless():
    rnd = random.Random(20261201)
    for _ in range(300):
        cap = rnd.choice([200, 500, 1000, 3000])
        sep = rnd.random() < 0.7
        rows = rnd.randint(0, 80)
        hdr = "| " + "列" * rnd.randint(1, 60) + " |" + ("\n|---|" if sep else "")
        body = "\n".join("| " + "字，" * rnd.randint(0, 2500) + " |" for _ in range(rows))
        table = hdr + ("\n" + body if body else "")
        parts = split_table_markdown(table, cap)
        if len(table) > cap:
            assert all(len(p) <= cap for p in parts), (cap, max(len(p) for p in parts))
        assert _nows(table) in _nows(table)  # sanity
        # every body char survives, in order
        joined = _nows("".join(parts))
        it = iter(joined)
        assert all(ch in it for ch in _nows(body))


def test_enhanced_vision_paths_share_the_cap():
    """DocumentProcessor._split_large_table (enhanced + vision paths) now has the same guarantee."""
    row = "| " + "x" * 9000 + " |"
    parts = DocumentProcessor._split_large_table("| h |\n|---|\n" + row, 3000)
    assert all(len(p) <= 3000 for p in parts)
    parts = DocumentProcessor._split_large_table("| h |\n" + row, 3000)  # < 3 lines, no separator
    assert all(len(p) <= 3000 for p in parts)


def test_table_chunk_cap_setting():
    from app.config import Settings, table_chunk_cap
    s = Settings(_env_file=None, chunk_size=1000)
    assert table_chunk_cap(s) == 3000
    s = Settings(_env_file=None, chunk_size=1000, table_chunk_max_chars=1500)
    assert table_chunk_cap(s) == 1500


def test_dedup_keeps_split_table_parts_but_still_drops_real_duplicates():
    from langchain_core.documents import Document
    from app.services.chunk_utils import deduplicate_chunks
    header = "| 违法行为 | 处罚 |\n|---|---|"
    rows = [f"| 未按规定办理施工许可第{i}项 | 处以工程合同价款百分之一以上百分之二以下罚款 |" for i in range(200)]
    parts = split_table_markdown(header + "\n" + "\n".join(rows), 600)
    assert len(parts) > 3
    # control: untagged, these near-identical parts ARE collapsed by dedup (the risk is real)
    untagged = [Document(page_content=p, metadata={"chunk_type": "table"}) for p in parts]
    assert len(deduplicate_chunks(untagged)) < len(parts)
    tagged = [Document(page_content=p, metadata={"chunk_type": "table", "table_part": f"{k}/{len(parts)}"})
              for k, p in enumerate(parts, 1)]
    assert len(deduplicate_chunks(tagged)) == len(parts)
    # real duplicates (no table_part) are still removed
    dup = [Document(page_content="同一段文字。" * 20, metadata={}), Document(page_content="同一段文字。" * 20, metadata={})]
    assert len(deduplicate_chunks(dup)) == 1


def test_normalize_table_padding_docling_282_shape():
    from app.services.chunk_utils import normalize_table_padding
    padded = ("|    序号 | 违法行为                 | 依据      |\n"
              "|---------|--------------------------|-----------|\n"
              "|    1 | 未取得施工许可证擅自施工    | 第三条    |\n"
              "|    2 | 两个  空格在内容中 | 第十条 |")
    out = normalize_table_padding(padded)
    assert "  " not in out and "----" not in out
    assert out.split("\n")[0] == "| 序号 | 违法行为 | 依据 |"
    assert out.split("\n")[1] == "|---|---|---|"
    # content characters (non-whitespace, non-dash) are all kept
    strip = lambda s: "".join(ch for ch in s if not ch.isspace() and ch != "-")
    assert strip(out) == strip(padded)
    # non-table lines untouched
    assert normalize_table_padding("text  with   spaces") == "text  with   spaces"
    # then the header is short enough to be repeated after splitting
    wide = "| h1 | h2 |\n|" + "-" * 2000 + "|" + "-" * 50 + "|\n" + "\n".join(f"|  {i}" + " " * 1900 + f"| 值{i} |" for i in range(40))
    parts = split_table_markdown(normalize_table_padding(wide), 300)
    assert len(parts) > 1 and all(p.split("\n")[0] == "| h1 | h2 |" for p in parts)
