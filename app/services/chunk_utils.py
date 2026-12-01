"""Shared chunk quality utilities used by both docling and enhanced processors.

Functions:
- is_garbage_table: detect garbage markdown tables
- is_boilerplate_chunk: detect author footnotes, copyright, disclaimers
- deduplicate_chunks: remove exact-duplicate chunks
- tag_reference_chunks: tag reference-section chunks in metadata
- classify_section_type: classify a heading into a section type
- classify_section_from_headings: classify from a heading chain string
- enrich_section_metadata: add section_type metadata to all chunks
"""
import re
import logging

from langchain_core.documents import Document

logger = logging.getLogger(__name__)

_GENERIC_COL_RE = re.compile(r"^col\d+$", re.IGNORECASE)

# ── Boilerplate detection ────────────────────────────────────────────────

_BOILERPLATE_RE = re.compile(
    r"(?:"
    r"\*\s*Equal\s+contribution"
    r"|(?:^|\n)\s*[*†‡§¶]\s+\w"
    r"|(?:All|©)\s+rights?\s+reserved"
    r"|This\s+work\s+is\s+licensed\s+under"
    r"|Reprinted\s+with\s+permission"
    r"|Preprint\.?\s+Under\s+review"
    r"|Proceedings\s+of\s+the"
    r"|Published\s+as\s+a\s+conference"
    r"|Corresponding\s+author"
    r"|Author\s+contributions?"
    r"|These\s+authors?\s+contributed\s+equally"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

_BOILERPLATE_MAX_LENGTH = 300


def is_boilerplate_chunk(text: str) -> bool:
    """Detect boilerplate chunks: author footnotes, copyright, disclaimers.

    Only flags short chunks (<300 chars) to avoid false positives on real
    content that happens to contain a footnote marker.
    """
    if not text or len(text.strip()) > _BOILERPLATE_MAX_LENGTH:
        return False
    return bool(_BOILERPLATE_RE.search(text))


# ── Navigation (header / table-of-contents) chunks ───────────────────────
# A statute exported from a legal database starts with a block such as
#   中华人民共和国行政诉讼法(2014修正)
#   【发布部门】 全国人民代表大会
#   【发文字号】 主席令第15号 ...
#   目录 第一章 总则 第二章 受案范围 ...
# That chunk carries the title and version, so a question that NAMES the
# statute matches it strongly, but it holds no provision. Measured 2026-11-20
# on the 2014 Administrative Litigation Law: it is the doc's #1 chunk by
# embedding similarity for "2014年修正的《行政诉讼法》规定的起诉期限是多久",
# while the provision that answers (Art. 46) is #4.

_NAV_FIELD_RE = re.compile(r"【[^】\n]{1,8}】")
_NAV_CHAPTER_RE = re.compile(r"第[一二三四五六七八九十百零〇\d]+章")
_NAV_ARTICLE_RE = re.compile(r"第[一二三四五六七八九十百千零〇\d]+条")
NAV_MIN_FIELDS = 3
NAV_MIN_TOC_CHAPTERS = 3


def is_navigation_chunk(text: str) -> bool:
    """True for a header / table-of-contents chunk that contains no provision.

    Either >= NAV_MIN_FIELDS bracketed metadata fields (【发布部门】...), or a
    "目录" with >= NAV_MIN_TOC_CHAPTERS chapter headings, AND no article marker
    (第…条). A chunk that already contains an article is real content, even if
    a header sits on top of it.
    """
    if not text:
        return False
    if _NAV_ARTICLE_RE.search(text):
        return False
    if len(_NAV_FIELD_RE.findall(text)) >= NAV_MIN_FIELDS:
        return True
    return "目录" in text and len(_NAV_CHAPTER_RE.findall(text)) >= NAV_MIN_TOC_CHAPTERS

_REF_HEADING_KEYWORDS = re.compile(
    r"\b(references|bibliography|works\s+cited)\b", re.IGNORECASE
)


def is_garbage_table(markdown: str) -> bool:
    """Detect garbage tables that should be filtered out during ingestion.

    Returns True (garbage) for:
    - Empty / whitespace-only tables
    - Tables with 3+ generic column headers (Col1, Col2, ...)
    - Tables where >60% of cells are 1-2 chars AND total cells > 10
    """
    if not markdown or not markdown.strip():
        return True

    lines = [line.strip() for line in markdown.strip().splitlines() if line.strip()]
    if not lines:
        return True

    all_cells: list[str] = []
    header_cells: list[str] = []
    for idx, line in enumerate(lines):
        if re.fullmatch(r"[|\s:-]+", line):
            continue
        cells = [c.strip() for c in line.split("|") if c.strip()]
        all_cells.extend(cells)
        if idx == 0:
            header_cells = cells

    if not all_cells:
        return True

    generic_count = sum(1 for c in header_cells if _GENERIC_COL_RE.match(c))
    if generic_count >= 3:
        return True

    if len(all_cells) > 10:
        tiny = sum(1 for c in all_cells if len(c) <= 2)
        if tiny / len(all_cells) > 0.6:
            return True

    return False


_TABLE_SEPARATOR_RE = re.compile(r"^\|?[\s\-:|]+\|?$")
# Where a too-long row may be cut, best first. "" = hard cut at the budget.
_ROW_CUT_POINTS = ("\n", "。", "；", ";", "|", "，", ",", " ")


def _cut_long_text(text: str, budget: int) -> list[str]:
    """Cut `text` into pieces of at most `budget` chars, losslessly.

    Prefers the last cut point (sentence end, cell border, comma, space) inside
    the budget; falls back to a hard cut. "".join(result) == text.
    """
    pieces: list[str] = []
    rest = text
    while len(rest) > budget:
        window = rest[:budget]
        cut = -1
        for sep in _ROW_CUT_POINTS:
            pos = window.rfind(sep)
            if pos > budget // 4:  # never leave a sliver
                cut = pos + len(sep)
                break
        if cut <= 0:
            cut = budget
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        pieces.append(rest)
    return pieces


def normalize_table_padding(table: str) -> str:
    """Collapse column-width padding in a markdown table.

    docling >= 2.8x pads every cell to its column width (measured 2026-12-01: a 611-row table
    was 1,259,270 chars, 1,087,645 of them spaces; the same table ingested in June with an older
    docling had no padding). Padding carries no content but inflates chunks, dilutes embeddings
    and makes the header row as wide as the widest row. Table lines only: runs of spaces/tabs
    become one space, and separator dashes become "---". Non-table lines are left untouched.
    """
    out = []
    for line in table.split("\n"):
        if line.lstrip().startswith("|"):
            line = re.sub(r"[ \t]{2,}", " ", line)
            if _TABLE_SEPARATOR_RE.match(line.strip()):
                line = re.sub(r"-{4,}", "---", line)
        out.append(line)
    return "\n".join(out)


def split_table_markdown(table: str, max_chars: int) -> list[str]:
    """Split a markdown table into parts of at most `max_chars` chars each.

    Every part repeats the header (header row + `|---|` separator when present)
    so it stays a readable table. A single row longer than the budget is cut
    into pieces (each under the header). Tables with no separator row, or with
    fewer than 3 lines, are split too: the cap is a hard guarantee, because an
    uncapped table chunk once reached 171,396 chars and was unreadable through
    the MCP (2026-12-01).

    No content is dropped: the body rows (and row pieces) appear in order across
    the parts. If the header itself is longer than half the budget it is not
    repeated; it is treated as body text instead.
    """
    if max_chars <= 0 or len(table) <= max_chars:
        return [table]

    lines = table.split("\n")
    if len(lines) >= 2 and _TABLE_SEPARATOR_RE.match(lines[1].strip()) and "-" in lines[1]:
        header_lines, body = lines[:2], lines[2:]
    else:
        header_lines, body = lines[:1], lines[1:]
    header = "\n".join(header_lines)
    if len(header) > max_chars // 2:
        header, body = "", lines

    prefix = header + "\n" if header else ""
    budget = max_chars - len(prefix)

    parts: list[str] = []
    current: list[str] = []
    size = 0

    def flush():
        nonlocal current, size
        if current:
            parts.append(prefix + "\n".join(current))
            current, size = [], 0

    for row in body:
        if len(row) > budget:
            flush()
            for piece in _cut_long_text(row, budget):
                parts.append(prefix + piece)
            continue
        add = len(row) + (1 if current else 0)
        if current and size + add > budget:
            flush()
            add = len(row)
        current.append(row)
        size += add
    flush()
    return parts or [table]


def _trigram_set(text: str) -> set[str]:
    """Generate character trigrams from normalized text."""
    t = text.lower().strip()
    if len(t) < 3:
        return {t}
    return {t[i:i+3] for i in range(len(t) - 2)}


def _token_set(text: str) -> set[str]:
    """Generate token set from text, excluding short stopwords."""
    tokens = text.lower().split()
    return {t for t in tokens if len(t) > 2}


def _hybrid_jaccard(a: str, b: str) -> float:
    """Compute max of trigram Jaccard and token Jaccard similarity."""
    tri_a, tri_b = _trigram_set(a), _trigram_set(b)
    tok_a, tok_b = _token_set(a), _token_set(b)

    tri_sim = len(tri_a & tri_b) / len(tri_a | tri_b) if (tri_a | tri_b) else 0.0
    tok_sim = len(tok_a & tok_b) / len(tok_a | tok_b) if (tok_a | tok_b) else 0.0

    return max(tri_sim, tok_sim)


def deduplicate_chunks(chunks: list, threshold: float = 0.7) -> list:
    """Remove near-duplicate chunks using hybrid trigram-token Jaccard similarity.

    Keeps the first occurrence, removes later chunks that exceed the threshold.
    """
    if not chunks:
        return []

    kept = []
    for chunk in chunks:
        # Parts of one split table are distinct rows under a repeated header, so they look
        # alike by construction (penalty-standard tables repeat near-identical clauses).
        # Never drop one as a "duplicate": that would silently delete table rows.
        if (getattr(chunk, "metadata", None) or {}).get("table_part"):
            kept.append(chunk)
            continue
        text = chunk.page_content.strip()
        is_dup = False
        for existing in kept:
            if _hybrid_jaccard(text, existing.page_content.strip()) >= threshold:
                is_dup = True
                break
        if not is_dup:
            kept.append(chunk)
    return kept


def tag_reference_chunks(chunks: list[Document]) -> None:
    """Tag reference-section chunks in-place with metadata["section"] = "references".

    Detection methods (in order):
    1. Heading-based: chunk metadata["headings"] contains References / Bibliography / Works Cited
    2. Text-based fallback: uses is_reference_entry() from app.rag.chain
    """
    from app.rag.chain import is_reference_entry

    for chunk in chunks:
        if chunk.metadata.get("section") == "references":
            continue
        headings = chunk.metadata.get("headings", "")
        if headings and _REF_HEADING_KEYWORDS.search(headings):
            chunk.metadata["section"] = "references"
        elif is_reference_entry(chunk.page_content):
            chunk.metadata["section"] = "references"


# ── Section type classifier ───────────────────────────────────────────────

# Prefix pattern: optional leading section number like "3", "3.1", "3.1.2 "
_SEC_NUM = r"(?:^|\d+(?:\.\d+)*[\.\s]*)"

_SECTION_PATTERNS = [
    ("abstract",       re.compile(_SEC_NUM + r"abstract", re.IGNORECASE)),
    ("introduction",   re.compile(_SEC_NUM + r"introduction", re.IGNORECASE)),
    ("related_work",   re.compile(_SEC_NUM + r"(?:related\s+work|background|prior\s+work)", re.IGNORECASE)),
    ("methods",        re.compile(_SEC_NUM + r"(?:method|model|architecture|approach|framework|system|design|formulation|proposed)", re.IGNORECASE)),
    ("training",       re.compile(_SEC_NUM + r"(?:training|implementation|setup|configuration)", re.IGNORECASE)),
    ("results",        re.compile(_SEC_NUM + r"(?:result|experiment|evaluation|empirical|ablation|analysis|performance)", re.IGNORECASE)),
    ("discussion",     re.compile(_SEC_NUM + r"(?:discussion|conclusion|future\s+work|limitation|summary)", re.IGNORECASE)),
    ("references",     re.compile(_SEC_NUM + r"(?:references|bibliography|works\s+cited)", re.IGNORECASE)),
    ("appendix",       re.compile(_SEC_NUM + r"(?:appendix|supplementary|supplemental)", re.IGNORECASE)),
    ("acknowledgment", re.compile(_SEC_NUM + r"(?:acknowledg)", re.IGNORECASE)),
]


def classify_section_type(heading: str | None) -> str:
    """Classify a heading into a section type.

    Returns one of: abstract, introduction, related_work, methods, training,
    results, discussion, references, appendix, acknowledgment, body.
    """
    if not heading:
        return "body"
    cleaned = heading.strip()
    for pattern_name, pattern in _SECTION_PATTERNS:
        if pattern.search(cleaned):
            return pattern_name
    return "body"


def classify_section_from_headings(headings_str: str | None) -> str:
    """Classify from a heading chain like '3 Model Architecture > 3.1 Attention'.

    Uses the top-level (first) heading for classification.
    """
    if not headings_str:
        return "body"
    top = headings_str.split(" > ")[0].strip()
    return classify_section_type(top)


def enrich_section_metadata(chunks: list[Document]) -> None:
    """Add ``section_type`` metadata to all chunks in-place.

    - Text chunks with ``headings``: classified via :func:`classify_section_from_headings`
    - Text chunks already tagged ``section=references``: set ``section_type=references``
    - Visual chunks (table/image/formula) without headings: inherit from nearest
      text chunk by page proximity
    """
    # First pass: classify text chunks that have headings or reference tags
    for chunk in chunks:
        if chunk.metadata.get("headings"):
            chunk.metadata["section_type"] = classify_section_from_headings(
                chunk.metadata["headings"]
            )
        elif chunk.metadata.get("section") == "references":
            chunk.metadata["section_type"] = "references"

    # Second pass: visual chunks inherit from nearest text chunk
    page_sections: dict[int, str] = {}
    for chunk in chunks:
        if chunk.metadata.get("chunk_type") == "text" and "section_type" in chunk.metadata:
            page = chunk.metadata.get("page", 0)
            page_sections[page] = chunk.metadata["section_type"]

    for chunk in chunks:
        if "section_type" in chunk.metadata:
            continue
        page = chunk.metadata.get("page", 0)
        best_section = "body"
        best_dist = float("inf")
        for p, sec in page_sections.items():
            dist = abs(p - page)
            if dist < best_dist or (dist == best_dist and p <= page):
                best_dist = dist
                best_section = sec
        chunk.metadata["section_type"] = best_section
