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
