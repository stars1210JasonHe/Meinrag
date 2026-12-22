"""memory_links: what a newer statement says about an older one, and what the lawyer decided

Revision ID: f6b8d0e2a4c3
Revises: d2f4a6c8e0b1
Create Date: 2026-12-22 19:00:00.000000

The downgrade keeps only "supersedes" links: the older code knows no other relation.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f6b8d0e2a4c3"
down_revision: Union[str, Sequence[str], None] = "d2f4a6c8e0b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = (
    ("changed", sa.Text()), ("still_holds", sa.Text()), ("old_date", sa.Date()), ("new_date", sa.Date()),
    ("relation_before", sa.String(length=16)), ("decided_by", sa.String(length=100)),
    ("decided_words", sa.Text()), ("decided_at", sa.DateTime(timezone=True)),
)
NAME = "ck_memory_link_relation"
OLD = "relation IN ('supersedes')"
NEW = "relation IN ('supersedes', 'amends', 'disputed', 'unsure', 'rejected', 'unrelated')"


def _check(condition: str) -> None:
    if op.get_bind().dialect.name == "sqlite":
        # SQLite cannot alter a CHECK: the table is rebuilt, and named checks are not carried
        # over by the rebuild, so the unchanged one is listed too.
        with op.batch_alter_table("memory_links", recreate="always", table_args=(
                sa.CheckConstraint("from_fact_id <> to_fact_id", name="ck_memory_link_not_self"),
                sa.CheckConstraint(condition, name=NAME))):
            pass
    else:
        op.drop_constraint(NAME, "memory_links", type_="check")
        op.create_check_constraint(NAME, "memory_links", condition)


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("memory_links", sa.Column(name, type_, nullable=True))
    _check(NEW)


def downgrade() -> None:
    op.execute("DELETE FROM memory_links WHERE relation <> 'supersedes'")
    _check(OLD)
    for name, _ in reversed(COLUMNS):
        op.drop_column("memory_links", name)
