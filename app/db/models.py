"""SQLAlchemy ORM models for MEINRAG."""
from datetime import date, datetime, timezone

from sqlalchemy import (
    String, Text, Integer, Float, DateTime, ForeignKey, CheckConstraint, UniqueConstraint, Index, JSON,
    LargeBinary, Boolean, Date,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class UserModel(Base):
    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(String(50), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    documents: Mapped[list["DocumentModel"]] = relationship(
        back_populates="user", cascade="all, delete-orphan",
    )
    sessions: Mapped[list["ChatSessionModel"]] = relationship(
        back_populates="user",
    )


class DocumentModel(Base):
    __tablename__ = "documents"

    doc_id: Mapped[str] = mapped_column(String(12), primary_key=True)
    filename: Mapped[str] = mapped_column(String(500), nullable=False)
    file_type: Mapped[str] = mapped_column(String(20), nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    user_id: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    # sha256 over the CLEANED chunk text (post-clean, pre-anonymization). Catches
    # duplicates that file_hash misses — same document re-exported with different
    # portal noise/timestamps has different raw bytes but identical content_hash.
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="ready")
    primary_category: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    subtags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    user: Mapped["UserModel"] = relationship(back_populates="documents")
    collections: Mapped[list["DocumentCollectionModel"]] = relationship(
        back_populates="document", cascade="all, delete-orphan",
    )

    def to_dict(self) -> dict:
        """Return dict matching the API response format."""
        result = {
            "doc_id": self.doc_id,
            "filename": self.filename,
            "file_type": self.file_type,
            "chunk_count": self.chunk_count,
            "primary_category": self.primary_category,
            "subtags": list(self.subtags or []),
            "collections": [dc.collection for dc in self.collections],
            "user_id": self.user_id,
            "uploaded_at": self.uploaded_at.isoformat(),
            "status": self.status,
        }
        if self.file_hash:
            result["file_hash"] = self.file_hash
        if self.content_hash:
            result["content_hash"] = self.content_hash
        if self.summary is not None:
            result["summary"] = self.summary
        return result


class DocumentCollectionModel(Base):
    __tablename__ = "document_collections"

    doc_id: Mapped[str] = mapped_column(
        String(12),
        ForeignKey("documents.doc_id", ondelete="CASCADE"),
        primary_key=True,
    )
    collection: Mapped[str] = mapped_column(String(200), primary_key=True, index=True)

    document: Mapped["DocumentModel"] = relationship(back_populates="collections")


class ChatSessionModel(Base):
    __tablename__ = "chat_sessions"

    session_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(
        String(50),
        ForeignKey("users.user_id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    last_access: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    scope_type: Mapped[str | None] = mapped_column(String(20), nullable=True)
    scope_value: Mapped[str | None] = mapped_column(String(200), nullable=True)

    __table_args__ = (
        Index("ix_chat_sessions_user_id", "user_id"),
    )

    user: Mapped["UserModel | None"] = relationship(back_populates="sessions")
    messages: Mapped[list["ChatMessageModel"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="ChatMessageModel.created_at",
    )


class ChatMessageModel(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(10), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    sources_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        CheckConstraint("role IN ('human', 'ai')", name="ck_message_role"),
        Index("ix_messages_session_created", "session_id", "created_at"),
    )

    session: Mapped["ChatSessionModel"] = relationship(back_populates="messages")


class AnonymizationMappingModel(Base):
    """Reversible pseudonym ↔ original entity mapping.

    `original_text_encrypted` is Fernet-encrypted ciphertext of the
    original entity (e.g. "张三", "john.doe@example.com"). Decryption
    happens at retrieval time for authorized users; the vector store and
    embedding API never see plaintext.

    Per-doc rows; the same entity in two different documents may have
    different pseudonyms (intentional — registries are per-document for
    cross-doc isolation).
    """
    __tablename__ = "anonymization_mappings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(12),
        ForeignKey("documents.doc_id", ondelete="CASCADE"),
        nullable=False,
    )
    original_text_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    pseudonym: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        Index("ix_anon_mappings_doc", "document_id"),
        Index("ix_anon_mappings_pseudonym", "document_id", "pseudonym"),
        UniqueConstraint(
            "document_id", "pseudonym",
            name="uq_anon_mappings_doc_pseudonym",
        ),
    )


class AnonymizationAuditEntryModel(Base):
    """Append-only audit log for anonymize/deanonymize/view events.

    Retention: 2y (GDPR) / 6y (HIPAA). On source-doc delete, rows are
    kept with `source_deleted_at` populated; the compliance trail must
    outlive the data it describes.
    """
    __tablename__ = "anonymization_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(String(12), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    entity_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )
    source_deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )

    __table_args__ = (
        CheckConstraint(
            "action IN ('anonymize', 'deanonymize', 'view')",
            name="ck_anon_audit_action",
        ),
        Index("ix_anon_audit_doc", "document_id", "timestamp"),
    )


class ChunkEdgeModel(Base):
    __tablename__ = "chunk_edges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_doc_id: Mapped[str] = mapped_column(String(12), nullable=False)
    source_chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    target_doc_id: Mapped[str] = mapped_column(String(12), nullable=False)
    target_chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    relation: Mapped[str] = mapped_column(String(20), nullable=False)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("ix_edges_source", "source_doc_id", "source_chunk_index"),
        Index("ix_edges_target", "target_doc_id", "target_chunk_index"),
        Index("ix_edges_relation", "relation"),
    )


# ─── Client memory (/memory) ─────────────────────────────────────────────────
# A lawyer's per-client store of verbatim meeting transcripts. Deliberately NOT
# linked to documents / chunk_edges / chat_* : no existing route reads these
# tables, and the per-client vector indexes live outside the main and summary
# FAISS directories (see app/memory/index.py).


class MemoryClientModel(Base):
    __tablename__ = "memory_clients"

    client_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(
        String(50),
        # RESTRICT, not CASCADE: a cascade would remove these rows but leave the
        # per-client index dirs (verbatim text) on disk. A user who owns clients cannot
        # be deleted until each client has gone through DELETE /memory/clients/{id}.
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    # 'active' | 'deleting' | 'deleted'. 'deleting' is written and committed BEFORE any
    # data is removed, so an interrupted delete is visible and can be resumed. When the
    # delete finishes the row is KEPT as a permanent tombstone ('deleted', display_name
    # scrubbed): every writer re-reads this row inside the per-client write lock just
    # before writing, so a late write finds 'deleted' instead of finding nothing.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        CheckConstraint("status IN ('active', 'deleting', 'deleted')",
                        name="ck_memory_client_status"),
        Index("ix_memory_clients_owner", "owner_user_id"),
    )


# Whose words a session holds. Later quote provenance (P2) must never label text as a
# client statement unless its session is 'client_conversation'.
MEMORY_SOURCE_TYPES = ("client_conversation", "lawyer_message", "assistant_reply", "manual_note")


class MemorySessionModel(Base):
    """One meeting/note. `text` is the full verbatim text and is never trimmed."""
    __tablename__ = "memory_sessions"

    session_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("memory_clients.client_id", ondelete="CASCADE"),
        nullable=False,
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        Index("ix_memory_sessions_client", "client_id", "occurred_at"),
        CheckConstraint(
            "source_type IN ('client_conversation', 'lawyer_message', 'assistant_reply', 'manual_note')",
            name="ck_memory_session_source_type"),
    )


class MemoryChunkModel(Base):
    """A slice of one session: text == session.text[start_char:end_char], always."""
    __tablename__ = "memory_chunks"

    chunk_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("memory_clients.client_id", ondelete="CASCADE"),
        nullable=False,
    )
    session_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("memory_sessions.session_id", ondelete="CASCADE"),
        nullable=False,
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    start_char: Mapped[int] = mapped_column(Integer, nullable=False)
    end_char: Mapped[int] = mapped_column(Integer, nullable=False)
    # The turn's speaker label when the session has "Speaker: ..." turns, else NULL.
    # Kept per chunk because a long turn split by chunk_size loses its label in the
    # second and later pieces.
    speaker: Mapped[str | None] = mapped_column(String(100), nullable=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        Index("ix_memory_chunks_client", "client_id"),
        Index("ix_memory_chunks_session", "session_id", "chunk_index"),
    )


class MemoryTokenModel(Base):
    """A bearer token for /memory (design §6): the isolation boundary.

    Only sha256(raw token) is stored. The raw token is shown once by
    `python -m app.memory.tokens issue` and exists nowhere else. No HTTP route
    creates, lists or revokes tokens.
    """
    __tablename__ = "memory_tokens"

    token_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String(200), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("users.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @staticmethod
    def hash_raw(raw: str) -> str:
        """The one definition of how a raw token is stored and looked up."""
        import hashlib
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class MemoryTokenClientModel(Base):
    """Which clients a token may reach. A client outside its token's set answers 404."""
    __tablename__ = "memory_token_clients"

    token_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("memory_tokens.token_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    client_id: Mapped[str] = mapped_column(
        String(32),
        ForeignKey("memory_clients.client_id", ondelete="RESTRICT"),
        primary_key=True,
    )

    __table_args__ = (
        Index("ix_memory_token_clients_client", "client_id"),
    )


# ─── Client memory P2: facts, entities, supersession links ───────────────────
# Design v0.5 §3 "P2 才建". Every fact carries a verbatim quote whose offsets index
# its session's text: session.text[quote_start:quote_end] == quote (checked at write
# AND again at read; app/memory/extraction.py). Deleting a client removes all of
# these rows and the fact index (app/memory/service.py delete_client).

MEMORY_FACT_TYPES = ("client_statement", "lawyer_opinion", "deadline_todo", "document")
# 'active' / 'superseded' for every type; 'open' / 'done' only for deadline_todo.
MEMORY_FACT_STATUSES = ("active", "open", "done", "superseded")
MEMORY_SPEAKER_ROLES = ("client", "lawyer", "assistant", "unknown")


class MemoryFactModel(Base):
    __tablename__ = "memory_facts"

    fact_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_clients.client_id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_sessions.session_id", ondelete="CASCADE"), nullable=False)
    fact_type: Mapped[str] = mapped_column(String(32), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # The turn label the quote sits in (verbatim), or NULL when the session has no turns.
    speaker: Mapped[str | None] = mapped_column(String(100), nullable=True)
    speaker_role: Mapped[str] = mapped_column(String(16), nullable=False)
    # When the statement was MADE: always the session's occurred_at (never model output).
    stated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # What the statement is ABOUT (model output, unverified; display/ordering only).
    event_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # deadline_todo only.
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    subject: Mapped[str | None] = mapped_column(String(200), nullable=True)
    subject_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # True: a newer statement on the same subject (same type, same speaker role)
    # replaces this one. False: statements on the subject can all hold together.
    exclusive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    quote: Mapped[str] = mapped_column(Text, nullable=False)
    quote_start: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_end: Mapped[int] = mapped_column(Integer, nullable=False)
    extractor_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    extractor_model: Mapped[str] = mapped_column(String(100), nullable=False)
    extractor_version: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        CheckConstraint(
            "fact_type IN ('client_statement', 'lawyer_opinion', 'deadline_todo', 'document')",
            name="ck_memory_fact_type"),
        CheckConstraint("status IN ('active', 'open', 'done', 'superseded')",
                        name="ck_memory_fact_status"),
        CheckConstraint("speaker_role IN ('client', 'lawyer', 'assistant', 'unknown')",
                        name="ck_memory_fact_speaker_role"),
        CheckConstraint("quote_end > quote_start AND quote_start >= 0",
                        name="ck_memory_fact_quote_span"),
        Index("ix_memory_facts_client", "client_id", "stated_at"),
        Index("ix_memory_facts_session", "session_id"),
    )


class MemoryEntityModel(Base):
    """A named thing mentioned by a client's facts. One row per (client, name_key)."""
    __tablename__ = "memory_entities"

    entity_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_clients.client_id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    name_key: Mapped[str] = mapped_column(String(200), nullable=False)
    aliases: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("client_id", "name_key", name="uq_memory_entity_name"),
    )


class MemoryFactEntityModel(Base):
    """fact -> entity, with where the entity is written in the fact's session."""
    __tablename__ = "memory_fact_entities"

    fact_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_facts.fact_id", ondelete="CASCADE"), primary_key=True)
    entity_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_entities.entity_id", ondelete="CASCADE"), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_clients.client_id", ondelete="CASCADE"), nullable=False)
    mention_start: Mapped[int] = mapped_column(Integer, nullable=False)
    mention_end: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index("ix_memory_fact_entities_entity", "entity_id"),
        Index("ix_memory_fact_entities_client", "client_id"),
    )


class MemoryLinkModel(Base):
    """from_fact (newer) says something about to_fact (older). Nothing is hidden because of a
    link: the reads show the older statement with a note.
      supersedes  the whole older statement no longer holds
      amends      part of it changed; still_holds says what is left
      disputed    someone other than the lawyer changed what the lawyer said: waits for the lawyer
      unsure      may be related, nobody has confirmed how
      rejected    the lawyer does not adopt this change (this pair only: the newer statement may
                  hold other things, so its status never changes)
      unrelated   the lawyer said the two have nothing to do with each other (no note)
    changed / still_holds / old_date / new_date are model output (display and ordering only)."""
    __tablename__ = "memory_links"

    link_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_clients.client_id", ondelete="CASCADE"), nullable=False)
    from_fact_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_facts.fact_id", ondelete="CASCADE"), nullable=False)
    to_fact_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_facts.fact_id", ondelete="CASCADE"), nullable=False)
    relation: Mapped[str] = mapped_column(String(16), nullable=False, default="supersedes")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    changed: Mapped[str | None] = mapped_column(Text, nullable=True)
    still_holds: Mapped[str | None] = mapped_column(Text, nullable=True)
    old_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    new_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # The relation before the lawyer decided (NULL = not decided), so a decision can be undone.
    relation_before: Mapped[str | None] = mapped_column(String(16), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    decided_words: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        CheckConstraint("relation IN ('supersedes', 'amends', 'disputed', 'unsure', 'rejected', 'unrelated')",
                        name="ck_memory_link_relation"),
        CheckConstraint("from_fact_id <> to_fact_id", name="ck_memory_link_not_self"),
        UniqueConstraint("from_fact_id", "to_fact_id", "relation", name="uq_memory_link"),
        Index("ix_memory_links_client", "client_id"),
    )


class MemoryLinkRunModel(Base):
    """The last accepted POST .../links-submitted of one client: counts only, never text.
    facts_digest says which state of the facts the links were made from; when it differs
    from the current one the links are out of date (links_current=false in the reads)."""
    __tablename__ = "memory_link_runs"

    client_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_clients.client_id", ondelete="CASCADE"), primary_key=True)
    facts_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(32), nullable=False)
    links: Mapped[int] = mapped_column(Integer, nullable=False)
    dropped: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)


class MemoryExtractionRunModel(Base):
    """The last extraction of one session: counts only, never text. Holds how many
    candidates the quote check (and the other checks) dropped, per reason."""
    __tablename__ = "memory_extraction_runs"

    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_clients.client_id", ondelete="CASCADE"), nullable=False)
    session_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("memory_sessions.session_id", ondelete="CASCADE"),
        nullable=False, unique=True)
    extractor_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    extractor_model: Mapped[str] = mapped_column(String(100), nullable=False)
    extractor_version: Mapped[str] = mapped_column(String(32), nullable=False)
    candidates: Mapped[int] = mapped_column(Integer, nullable=False)
    kept: Mapped[int] = mapped_column(Integer, nullable=False)
    dropped: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        Index("ix_memory_extraction_runs_client", "client_id"),
    )
