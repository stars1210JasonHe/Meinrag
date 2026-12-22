"""add memory_link_runs: which state of the facts a client's supersedes links were made from

Revision ID: d2f4a6c8e0b1
Revises: b5e8c4d2f7a9
Create Date: 2026-12-22 14:30:00.000000

Inert while CLIENT_MEMORY_LINK_SOURCE=subject: only POST .../links-submitted writes to it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d2f4a6c8e0b1"
down_revision: Union[str, Sequence[str], None] = "b5e8c4d2f7a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "memory_link_runs",
        sa.Column("client_id", sa.String(length=32),
                  sa.ForeignKey("memory_clients.client_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("facts_digest", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=100), nullable=False),
        sa.Column("prompt_version", sa.String(length=32), nullable=False),
        sa.Column("links", sa.Integer(), nullable=False),
        sa.Column("dropped", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("memory_link_runs")
