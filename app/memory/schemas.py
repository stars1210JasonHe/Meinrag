"""Request/response models for /memory."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, field_validator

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
    # submit_only: provider "submitted" -- the backend makes no extraction call; an
    # outside extractor posts its reply to POST .../extract-submitted.
    status: Literal["ok", "disabled", "failed", "submit_only"]
    report: ExtractionReport | None = None
    error: str | None = None         # exception class name only


class ChatMessage(BaseModel):
    role: Literal["system", "user"]
    content: str


class ExtractionInput(BaseModel):
    """GET .../sessions/{session_id}/extraction-input: the exact messages the OpenAI
    extractor would send for this session (OpenAIFactExtractor.build_messages)."""
    session_id: str
    prompt_version: str
    messages: list[ChatMessage]      # empty when too_long
    too_long: bool                   # len(text) > CLIENT_MEMORY_EXTRACTION_MAX_CHARS


class ExtractSubmittedRequest(BaseModel):
    """POST .../extract-submitted. `payloads` maps session_id -> the model's RAW reply
    (the JSON text it returned for that session's extraction-input). The session and
    payload limits are settings (CLIENT_MEMORY_SUBMIT_MAX_SESSIONS / _MAX_PAYLOAD_CHARS),
    checked in the route."""
    model: NoNulStr = Field(..., min_length=1, max_length=100)
    prompt_version: NoNulStr = Field(..., min_length=1, max_length=100)
    payloads: dict[str, NoNulStr] = Field(..., min_length=1)

    @field_validator("model")
    @classmethod
    def _model_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("model must not be blank")
        return v.strip()


class LinksInput(BaseModel):
    """GET .../links-input: all facts of the client, numbered, and the prompt that asks
    which statement replaces which."""
    client_id: str
    prompt_version: str
    facts_digest: str
    facts: int
    messages: list[ChatMessage]      # empty when the client has no facts


class LinksSubmittedRequest(BaseModel):
    """POST .../links-submitted. `payload` is the model's RAW reply to links-input."""
    model: NoNulStr = Field(..., min_length=1, max_length=100)
    prompt_version: NoNulStr = Field(..., min_length=1, max_length=100)
    facts_digest: str = Field(..., pattern=r"^[0-9a-f]{64}$")
    payload: NoNulStr = Field(..., min_length=1)


class LinksReport(BaseModel):
    facts: int
    submitted: int
    links_total: int
    by_relation: dict[str, int]
    kept_decisions: int              # links the lawyer had decided; a submission never changes them
    dropped: dict[str, int]          # malformed, unknown_number, duplicate, not_newer


class SessionCreated(SessionSummary):
    extraction: ExtractionOutcome


class ExtractorInfo(BaseModel):
    provider: str
    model: str
    version: str


class StatementNote(BaseModel):
    """The other statement of a link, as shown next to a fact. changed / still_holds and the
    dates are model output; text and quote are the other statement's own."""
    link_id: str
    relation: Literal["supersedes", "amends", "disputed", "unsure", "rejected"]
    fact_id: str
    session_id: str
    text: str
    quote: str | None                # null: the stored quote failed the read-time re-check
    speaker_role: str
    stated_at: datetime
    status: FactStatus
    changed: str | None
    still_holds: str | None
    old_date: _date | None
    new_date: _date | None
    date_alert: Literal["earlier", "unknown"] | None   # the older date may be too late
    decided_by: str | None
    decided_words: str | None
    decided_at: datetime | None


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
    changed_by: list[StatementNote]  # newer statements about this one, newest first
    changes: list[StatementNote]     # older statements this one is about
    entities: list[str]
    extractor: ExtractorInfo


class FactsResponse(BaseModel):
    client_id: str
    dropped_at_read: int             # facts whose quote failed the read-time re-check
    links_current: bool              # false: supersedes/status may miss the latest facts
    facts: list[FactOut]


class TimelineItem(FactOut):
    time: _date
    time_basis: Literal["event_date", "stated_at"]


class TimelineResponse(BaseModel):
    client_id: str
    dropped_at_read: int
    links_current: bool
    items: list[TimelineItem]


class OpenItem(FactOut):
    act_by: _date | None             # the date that counts now; unsettled = the earliest anyone gives
    date_alert: Literal["earlier", "unknown"] | None


class ComingEvent(FactOut):
    """Not a deadline: something said to happen on `when`. Show it apart from items, with its
    quote and session; unverified = only someone other than the lawyer said it.
    new_date_unknown = it was changed later and no settled new date for it is on a list: do not
    rely on `when`, ask. One statement can have several rows, one per date."""
    when: _date
    unverified: bool
    new_date_unknown: bool


class ToConfirm(BaseModel):
    """Someone other than the lawyer changed what the lawyer said. new.link_id is what
    POST .../links/{link_id}/decision takes."""
    old_fact_id: str
    old_text: str
    old_speaker_role: str
    old_stated_at: datetime
    new: StatementNote


class OpenItemsResponse(BaseModel):
    client_id: str
    dropped_at_read: int
    links_current: bool
    items: list[OpenItem]            # possibly earlier dates first, then by act_by
    changed_items: list[OpenItem]    # their successor is in items
    to_confirm: list[ToConfirm]
    coming_events: list[ComingEvent]    # by date; may fall on the same day as an item


class LinkDecisionRequest(BaseModel):
    """What the lawyer said about one link, in the lawyer's own words."""
    decision: Literal["confirm", "reject", "unrelated", "reopen"]
    decided_by: NoNulStr = Field(..., min_length=1, max_length=100, pattern=r"\S")
    words: NoNulStr = Field(..., min_length=1, max_length=2000, pattern=r"\S")
    whole: bool | None = None        # confirm only; null = whole unless part still holds


class LinkDecisionReport(BaseModel):
    link_id: str
    relation: str
    decided: bool
    old_fact_id: str
    old_status: FactStatus
    new_fact_id: str
    new_status: FactStatus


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
    kind: Literal["supersedes", "amends", "disputed", "unsure", "rejected", "mentions"]
    reason: str | None


class GraphResponse(BaseModel):
    client_id: str
    links_current: bool
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    sessions_extracted: int
    dropped_by_quote_check: int      # at extraction, summed over the client's sessions
    dropped_by_reason: dict[str, int]
    dropped_at_read: int


class RecallCRequest(BaseModel):
    query: NoNulStr = Field(..., min_length=1, max_length=2000)
    k: int | None = Field(None, ge=1, le=50)     # None = CLIENT_MEMORY_RECALL_C_K


class PassageNote(BaseModel):
    fact_id: str
    text: str
    status: FactStatus
    changed_by: list[StatementNote]
    changes: list[StatementNote]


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
    notes: list[PassageNote]         # statements in this passage that a link says something about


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
