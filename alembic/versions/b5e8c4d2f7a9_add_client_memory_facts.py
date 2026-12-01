"""add client memory P2 tables: facts, entities, fact-entities, supersedes links, extraction runs

Revision ID: b5e8c4d2f7a9
Revises: a7d3e9f1c2b4
Create Date: 2026-12-01 22:00:00.000000

Client memory P2 (neo outputs/2026-12-01-meinrag-client-memory-design-v0.5.md §3):
  - memory_facts            extracted facts; each carries a verbatim quote + offsets
                            into its session's text; stated_at and due_date separate
  - memory_entities         named things, one row per (client, normalised name)
  - memory_fact_entities    fact -> entity, with the mention's offsets
  - memory_links            ONLY 'supersedes' (newer fact -> older fact), with a reason
  - memory_extraction_runs  per-session counts (candidates / kept / dropped by reason)

Inert while CLIENT_MEMORY_EXTRACTION_ENABLED=false and POST .../extract is never
called: nothing writes to these tables.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b5e8c4d2f7a9"
down_revision: Union[str, Sequence[str], None] = "a7d3e9f1c2b4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _client_fk():
    return sa.ForeignKey("memory_clients.client_id", ondelete="CASCADE")


def upgrade() -> None:
    op.create_table(
        "memory_facts",
        sa.Column("fact_id", sa.String(length=32), primary_key=True),
        sa.Column("client_id", sa.String(length=32), _client_fk(), nullable=False),
        sa.Column("session_id", sa.String(length=32),
                  sa.ForeignKey("memory_sessions.session_id", ondelete="CASCADE"), nullable=False),
        sa.Column("fact_type", sa.String(length=32), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("speaker", sa.String(length=100), nullable=True),
        sa.Column("speaker_role", sa.String(length=16), nullable=False),
        sa.Column("stated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("event_date", sa.Date(), nullable=True),
        sa.Column("due_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=True),
        sa.Column("subject_key", sa.String(length=200), nullable=True),
        sa.Column("exclusive", sa.Boolean(), nullable=False),
        sa.Column("quote", sa.Text(), nullable=False),
        sa.Column("quote_start", sa.Integer(), nullable=False),
        sa.Column("quote_end", sa.Integer(), nullable=False),
        sa.Column("extractor_provider", sa.String(length=32), nullable=False),
        sa.Column("extractor_model", sa.String(length=100), nullable=False),
        sa.Column("extractor_version", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "fact_type IN ('client_statement', 'lawyer_opinion', 'deadline_todo', 'document')",
            name="ck_memory_fact_type"),
        sa.CheckConstraint("status IN ('active', 'open', 'done', 'superseded')",
                           name="ck_memory_fact_status"),
        sa.CheckConstraint("speaker_role IN ('client', 'lawyer', 'assistant', 'unknown')",
                           name="ck_memory_fact_speaker_role"),
        sa.CheckConstraint("quote_end > quote_start AND quote_start >= 0",
                           name="ck_memory_fact_quote_span"),
    )
    op.create_index("ix_memory_facts_client", "memory_facts", ["client_id", "stated_at"])
    op.create_index("ix_memory_facts_session", "memory_facts", ["session_id"])

    op.create_table(
        "memory_entities",
        sa.Column("entity_id", sa.String(length=32), primary_key=True),
        sa.Column("client_id", sa.String(length=32), _client_fk(), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("name_key", sa.String(length=200), nullable=False),
        sa.Column("aliases", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("client_id", "name_key", name="uq_memory_entity_name"),
    )

    op.create_table(
        "memory_fact_entities",
        sa.Column("fact_id", sa.String(length=32),
                  sa.ForeignKey("memory_facts.fact_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("entity_id", sa.String(length=32),
                  sa.ForeignKey("memory_entities.entity_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("client_id", sa.String(length=32), _client_fk(), nullable=False),
        sa.Column("mention_start", sa.Integer(), nullable=False),
        sa.Column("mention_end", sa.Integer(), nullable=False),
    )
    op.create_index("ix_memory_fact_entities_entity", "memory_fact_entities", ["entity_id"])
    op.create_index("ix_memory_fact_entities_client", "memory_fact_entities", ["client_id"])

    op.create_table(
        "memory_links",
        sa.Column("link_id", sa.String(length=32), primary_key=True),
        sa.Column("client_id", sa.String(length=32), _client_fk(), nullable=False),
        sa.Column("from_fact_id", sa.String(length=32),
                  sa.ForeignKey("memory_facts.fact_id", ondelete="CASCADE"), nullable=False),
        sa.Column("to_fact_id", sa.String(length=32),
                  sa.ForeignKey("memory_facts.fact_id", ondelete="CASCADE"), nullable=False),
        sa.Column("relation", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("relation IN ('supersedes')", name="ck_memory_link_relation"),
        sa.CheckConstraint("from_fact_id <> to_fact_id", name="ck_memory_link_not_self"),
        sa.UniqueConstraint("from_fact_id", "to_fact_id", "relation", name="uq_memory_link"),
    )
    op.create_index("ix_memory_links_client", "memory_links", ["client_id"])

    op.create_table(
        "memory_extraction_runs",
        sa.Column("run_id", sa.String(length=32), primary_key=True),
        sa.Column("client_id", sa.String(length=32), _client_fk(), nullable=False),
        sa.Column("session_id", sa.String(length=32),
                  sa.ForeignKey("memory_sessions.session_id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("extractor_provider", sa.String(length=32), nullable=False),
        sa.Column("extractor_model", sa.String(length=100), nullable=False),
        sa.Column("extractor_version", sa.String(length=32), nullable=False),
        sa.Column("candidates", sa.Integer(), nullable=False),
        sa.Column("kept", sa.Integer(), nullable=False),
        sa.Column("dropped", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_memory_extraction_runs_client", "memory_extraction_runs", ["client_id"])


def downgrade() -> None:
    op.drop_index("ix_memory_extraction_runs_client", table_name="memory_extraction_runs")
    op.drop_table("memory_extraction_runs")
    op.drop_index("ix_memory_links_client", table_name="memory_links")
    op.drop_table("memory_links")
    op.drop_index("ix_memory_fact_entities_client", table_name="memory_fact_entities")
    op.drop_index("ix_memory_fact_entities_entity", table_name="memory_fact_entities")
    op.drop_table("memory_fact_entities")
    op.drop_table("memory_entities")
    op.drop_index("ix_memory_facts_session", table_name="memory_facts")
    op.drop_index("ix_memory_facts_client", table_name="memory_facts")
    op.drop_table("memory_facts")
