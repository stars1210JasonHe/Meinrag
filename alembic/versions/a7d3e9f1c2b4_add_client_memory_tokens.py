"""add client memory bearer tokens (design §6)

Revision ID: a7d3e9f1c2b4
Revises: f3c1d2e4a5b6
Create Date: 2026-12-01 18:00:00.000000

  - memory_tokens         sha256 of each bearer token (never the token), label,
                          owner, revoked_at
  - memory_token_clients  which clients each token may reach

Tokens are issued, granted and revoked only by `python -m app.memory.tokens`.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a7d3e9f1c2b4"
down_revision: Union[str, Sequence[str], None] = "f3c1d2e4a5b6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "memory_tokens",
        sa.Column("token_id", sa.String(length=32), primary_key=True),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column("label", sa.String(length=200), nullable=False),
        sa.Column(
            "owner_user_id",
            sa.String(length=50),
            sa.ForeignKey("users.user_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "memory_token_clients",
        sa.Column(
            "token_id",
            sa.String(length=32),
            sa.ForeignKey("memory_tokens.token_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
        sa.Column(
            "client_id",
            sa.String(length=32),
            sa.ForeignKey("memory_clients.client_id", ondelete="RESTRICT"),
            primary_key=True,
        ),
    )
    op.create_index("ix_memory_token_clients_client", "memory_token_clients", ["client_id"])


def downgrade() -> None:
    op.drop_index("ix_memory_token_clients_client", table_name="memory_token_clients")
    op.drop_table("memory_token_clients")
    op.drop_table("memory_tokens")
