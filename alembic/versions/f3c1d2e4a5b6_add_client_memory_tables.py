"""add client memory tables (P1: clients, sessions, chunks)

Revision ID: f3c1d2e4a5b6
Revises: e1f2a3b4c5d6
Create Date: 2026-12-01 14:00:00.000000

Client memory P1 (neo outputs/2026-12-01-meinrag-client-memory-design-v0.2.md §3):
  - memory_clients   one row per client; kept as a scrubbed 'deleted' tombstone
  - memory_sessions  full verbatim meeting text, never trimmed
  - memory_chunks    slices of a session, text == session.text[start_char:end_char]

The P2 tables (memory_facts / memory_entities / memory_fact_entities / memory_links)
are NOT created here; P2 adds them in its own migration.

Inert while CLIENT_MEMORY_ENABLED=false: nothing writes to these tables.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f3c1d2e4a5b6"
down_revision: Union[str, Sequence[str], None] = "e1f2a3b4c5d6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "memory_clients",
        sa.Column("client_id", sa.String(length=32), primary_key=True),
        sa.Column("display_name", sa.String(length=200), nullable=False),
        sa.Column(
            "owner_user_id",
            sa.String(length=50),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('active', 'deleting', 'deleted')",
                           name="ck_memory_client_status"),
    )
    op.create_index("ix_memory_clients_owner", "memory_clients", ["owner_user_id"])

    op.create_table(
        "memory_sessions",
        sa.Column("session_id", sa.String(length=32), primary_key=True),
        sa.Column(
            "client_id",
            sa.String(length=32),
            sa.ForeignKey("memory_clients.client_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(length=200), nullable=True),
        sa.Column("source_type", sa.String(length=32), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "source_type IN ('client_conversation', 'lawyer_message', 'assistant_reply', 'manual_note')",
            name="ck_memory_session_source_type"),
    )
    op.create_index("ix_memory_sessions_client", "memory_sessions", ["client_id", "occurred_at"])

    op.create_table(
        "memory_chunks",
        sa.Column("chunk_id", sa.String(length=32), primary_key=True),
        sa.Column(
            "client_id",
            sa.String(length=32),
            sa.ForeignKey("memory_clients.client_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "session_id",
            sa.String(length=32),
            sa.ForeignKey("memory_sessions.session_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("start_char", sa.Integer(), nullable=False),
        sa.Column("end_char", sa.Integer(), nullable=False),
        sa.Column("speaker", sa.String(length=100), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
    )
    op.create_index("ix_memory_chunks_client", "memory_chunks", ["client_id"])
    op.create_index("ix_memory_chunks_session", "memory_chunks", ["session_id", "chunk_index"])


def downgrade() -> None:
    op.drop_index("ix_memory_chunks_session", table_name="memory_chunks")
    op.drop_index("ix_memory_chunks_client", table_name="memory_chunks")
    op.drop_table("memory_chunks")
    op.drop_index("ix_memory_sessions_client", table_name="memory_sessions")
    op.drop_table("memory_sessions")
    op.drop_index("ix_memory_clients_owner", table_name="memory_clients")
    op.drop_table("memory_clients")
