"""Request/response models for /memory."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field

# Must match app.db.models.MEMORY_SOURCE_TYPES (tests/test_client_memory_api.py checks it).
SourceType = Literal["client_conversation", "lawyer_message", "assistant_reply", "manual_note"]


def _no_nul(v: str | None) -> str | None:
    # PostgreSQL text cannot hold U+0000: the INSERT fails with a DataError whose
    # message carries the bound parameters (the verbatim text). SQLite accepts it, so
    # tests would never see that failure -- reject at validation instead.
    if v is not None and "\x00" in v:
        raise ValueError("must not contain NUL (U+0000) characters")
    return v


NoNulStr = Annotated[str, AfterValidator(_no_nul)]


class ClientCreate(BaseModel):
    display_name: NoNulStr = Field(..., min_length=1, max_length=200)


class ClientInfo(BaseModel):
    client_id: str
    display_name: str
    status: str
    created_at: datetime


class SessionCreate(BaseModel):
    # The upper bound is settings.memory_max_session_chars, checked in the route
    # (a Field max_length cannot read settings).
    text: NoNulStr = Field(..., min_length=1)
    # Whose words these are. Required: nothing may default to "client said it".
    source_type: SourceType
    occurred_at: datetime | None = None
    source: NoNulStr | None = Field(None, max_length=200)


class SessionSummary(BaseModel):
    session_id: str
    occurred_at: datetime
    source: str | None
    source_type: SourceType
    char_count: int
    chunk_count: int


class SessionDetail(SessionSummary):
    text: str


class RecallRequest(BaseModel):
    query: NoNulStr = Field(..., min_length=1, max_length=2000)
    k: int = Field(5, ge=1, le=50)


class RecallHit(BaseModel):
    chunk_id: str
    session_id: str
    chunk_index: int
    start_char: int
    end_char: int
    speaker: str | None
    text: str
    occurred_at: datetime
    source: str | None
    source_type: SourceType
    score: float                 # reciprocal-rank-fusion score (higher = better)
    vector_rank: int | None
    vector_score: float | None   # cosine similarity
    bm25_rank: int | None
    bm25_score: float | None


class RecallResponse(BaseModel):
    client_id: str
    query: str
    results: list[RecallHit]


class DeleteResponse(BaseModel):
    client_id: str
    deleted: bool
    remaining: dict[str, int | bool]


class FullTextSession(BaseModel):
    session_id: str
    occurred_at: datetime
    source: str | None
    source_type: SourceType
    start_char: int      # text[start_char:end_char] == this session's verbatim text
    end_char: int


class FullTextResponse(BaseModel):
    client_id: str
    session_count: int
    total_chars: int     # len(text), headers and separators included
    verbatim_chars: int  # sum of the sessions' own lengths
    sessions: list[FullTextSession]
    text: str


# ─── P2: facts, timeline, open items, graph, extraction, recall arm C ────────
from datetime import date as _date  # noqa: E402

FactType = Literal["client_statement", "lawyer_opinion", "deadline_todo", "document"]
FactStatus = Literal["active", "open", "done", "superseded"]


class ExtractionReport(BaseModel):
    sessions: int
    candidates: int
    kept: int
    dropped: dict[str, int]          # reason -> count (quote check, attribution, ...)
    dropped_by_quote_check: int
    entities_dropped: int
    facts_total: int
    links_total: int
    facts_without_vector: int


class ExtractionOutcome(BaseModel):
    status: Literal["ok", "disabled", "failed"]
    report: ExtractionReport | None = None
    error: str | None = None         # exception class name only


class SessionCreated(SessionSummary):
    extraction: ExtractionOutcome


class ExtractorInfo(BaseModel):
    provider: str
    model: str
    version: str


class FactOut(BaseModel):
    fact_id: str
    session_id: str
    fact_type: FactType
    text: str
    speaker: str | None
    speaker_role: str
    source_type: SourceType
    stated_at: datetime              # when it was said (= the session's occurred_at)
    event_date: _date | None         # what it is about (extractor output, unverified)
    due_date: _date | None
    status: FactStatus
    subject: str | None
    exclusive: bool
    quote: str                       # == session.text[quote_start:quote_end], re-checked on read
    quote_start: int
    quote_end: int
    supersedes: list[str]
    superseded_by: list[str]
    entities: list[str]
    extractor: ExtractorInfo


class FactsResponse(BaseModel):
    client_id: str
    dropped_at_read: int             # facts whose quote failed the read-time re-check
    facts: list[FactOut]


class TimelineItem(FactOut):
    time: _date
    time_basis: Literal["event_date", "stated_at"]


class TimelineResponse(BaseModel):
    client_id: str
    dropped_at_read: int
    items: list[TimelineItem]


class OpenItemsResponse(BaseModel):
    client_id: str
    dropped_at_read: int
    items: list[FactOut]


class GraphNode(BaseModel):
    id: str
    kind: Literal["fact", "entity"]
    label: str
    session_id: str
    quote: str = Field(..., min_length=1)
    quote_start: int
    quote_end: int
    fact_type: FactType | None = None
    status: FactStatus | None = None
    speaker: str | None = None
    speaker_role: str | None = None
    stated_at: datetime | None = None
    aliases: list[str] | None = None


class GraphEdge(BaseModel):
    source: str
    target: str
    kind: Literal["supersedes", "mentions"]
    reason: str | None


class GraphResponse(BaseModel):
    client_id: str
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    sessions_extracted: int
    dropped_by_quote_check: int      # at extraction, summed over the client's sessions
    dropped_by_reason: dict[str, int]
    dropped_at_read: int


class RecallCRequest(BaseModel):
    query: NoNulStr = Field(..., min_length=1, max_length=2000)
    k: int | None = Field(None, ge=1, le=50)     # None = CLIENT_MEMORY_RECALL_C_K


class RecallCPassage(BaseModel):
    chunk_id: str
    session_id: str
    chunk_index: int
    start_char: int
    end_char: int
    speaker: str | None
    text: str
    occurred_at: datetime
    source: str | None
    source_type: SourceType
    via: Literal["recall", "fact"]   # 'fact' = added through a fact hit (not in the top-k)
    fact_ids: list[str]              # facts whose quote lies in this passage
    score: float | None
    vector_rank: int | None
    vector_score: float | None
    bm25_rank: int | None
    bm25_score: float | None


class FactHit(BaseModel):
    fact_id: str
    score: float
    chunk_ids: list[str]


class RecallCResponse(BaseModel):
    client_id: str
    query: str
    k: int
    max_fact_passages: int
    added_via_facts: int
    dropped_at_read: int
    results: list[RecallCPassage]
    fact_hits: list[FactHit]
