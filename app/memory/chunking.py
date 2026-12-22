"""Split a verbatim session into chunks whose offsets index the ORIGINAL text.

Invariant (tested): for every chunk, ``chunk.text == text[chunk.start:chunk.end]``.
Offsets are Python string indices, i.e. Unicode code points -- not bytes and not
UTF-16 units (a JS client slicing with them is off by one per astral character).

Rules:
- If the text has at least ``MIN_TURNS`` lines that look like ``Speaker: ...`` /
  ``说话人：...``, it is split at those lines, one turn per chunk. Text before the
  first turn line becomes its own chunk(s) with no speaker.
- Otherwise (or for a turn longer than ``chunk_size``) it is cut into windows of at
  most ``chunk_size`` characters overlapping by ``chunk_overlap``, preferring to end a
  window just after sentence punctuation or a newline.
- Leading/trailing whitespace is excluded from a chunk by moving its offsets, never
  by editing its text. Whitespace-only pieces produce no chunk.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# A turn line: optional indent, a short label without sentence punctuation, then an
# ASCII or full-width colon. The label may contain spaces ("Lawyer Wang") but not
# start with one. A short note in brackets may follow it ("黄女士（插话）：", "Li (phone):");
# it is not part of the label. Without this such a line stayed in the PREVIOUS speaker's
# turn (2026-12-22: 155 lines, in 20 of 36 evaluation sessions). 1-24 chars keeps "注意：本条..." style prose lines rare but possible;
# MIN_TURNS guards against a single such line turning prose into "turns".
_TURN_LINE = re.compile(
    r"^[ \t]*(?P<label>[^\s:：。，,.!?！？；;\"“”'‘’()（）\[\]【】][^\n:：。，,.!?！？；;\"“”()（）\[\]【】]{0,23})"
    r"[ \t]*(?:[（(](?P<note>[^\n:：()（）]{1,12})[)）][ \t]*)?[:：]",
    re.MULTILINE,
)
MIN_TURNS = 2
_BREAK_CHARS = "。！？!?.\n；;"


@dataclass(frozen=True)
class Chunk:
    start: int
    end: int
    text: str
    speaker: str | None


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _windows(text: str, start: int, end: int, size: int, overlap: int) -> list[tuple[int, int]]:
    """Cut text[start:end] into windows of <= size chars, overlapping by `overlap`."""
    start, end = _trim(text, start, end)
    if start >= end:
        return []
    if end - start <= size:
        return [(start, end)]
    overlap = max(0, min(overlap, size // 2))
    out: list[tuple[int, int]] = []
    pos = start
    while pos < end:
        hard = min(pos + size, end)
        cut = hard
        if hard < end:
            # Prefer a break in the last 30% of the window.
            floor = pos + int(size * 0.7)
            for i in range(hard, floor, -1):
                if text[i - 1] in _BREAK_CHARS:
                    cut = i
                    break
        s, e = _trim(text, pos, cut)
        if s < e:
            out.append((s, e))
        if cut >= end:
            break
        nxt = cut - overlap
        pos = nxt if nxt > pos else cut
    return out


def find_turns(text: str) -> list[tuple[int, str]]:
    """(line_start_offset, speaker_label) for every turn line, in order.

    A purely numeric label is a clock time ("10:30 ..."), not a speaker. KNOWN LIMIT:
    a line "10:30 王女士：..." is therefore not a turn line at all and stays inside
    the previous turn.
    """
    out = []
    for m in _TURN_LINE.finditer(text):
        label = m.group("label").strip()
        if label.isdigit():
            continue
        out.append((m.start(), label))
    return out


def turn_note(text: str, start: int) -> str:
    """The bracketed note of the turn line at `start` ("插话", "律师"), or ""."""
    m = _TURN_LINE.match(text, start)
    return (m.group("note") or "").strip() if m else ""


def split_session(text: str, chunk_size: int, chunk_overlap: int) -> list[Chunk]:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    turns = find_turns(text)
    spans: list[tuple[int, int, str | None]] = []
    if len(turns) >= MIN_TURNS:
        if turns[0][0] > 0:
            spans.append((0, turns[0][0], None))
        for i, (pos, label) in enumerate(turns):
            nxt = turns[i + 1][0] if i + 1 < len(turns) else len(text)
            spans.append((pos, nxt, label))
    else:
        spans.append((0, len(text), None))

    chunks: list[Chunk] = []
    for s, e, speaker in spans:
        for ws, we in _windows(text, s, e, chunk_size, chunk_overlap):
            chunks.append(Chunk(ws, we, text[ws:we], speaker))
    return chunks
