"""Request/response models for /memory."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class ClientCreate(BaseModel):
    display_name: str = Field(..., min_length=1, max_length=200)


class ClientInfo(BaseModel):
    client_id: str
    display_name: str
    status: str
    created_at: datetime


class SessionCreate(BaseModel):
    # The upper bound is settings.memory_max_session_chars, checked in the route
    # (a Field max_length cannot read settings).
    text: str = Field(..., min_length=1)
    occurred_at: datetime | None = None
    source: str | None = Field(None, max_length=200)


class SessionSummary(BaseModel):
    session_id: str
    occurred_at: datetime
    source: str | None
    char_count: int
    chunk_count: int


class SessionDetail(SessionSummary):
    text: str


class RecallRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=2000)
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
