"""memory_links: what a newer statement says about an older one, and what the lawyer decided

Revision ID: f6b8d0e2a4c3
Revises: d2f4a6c8e0b1
Create Date: 2026-12-22 19:00:00.000000

The downgrade keeps only undecided and confirmed "supersedes" links: the older code knows no
other relation, and it would show a "rejected" fact as an unknown status.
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
# (table, constraint, old condition, new condition)
CHECKS = (
    ("memory_links", "ck_memory_link_relation", "relation IN ('supersedes')",
     "relation IN ('supersedes', 'amends', 'disputed', 'unsure', 'rejected', 'unrelated')"),
    ("memory_facts", "ck_memory_fact_status", "status IN ('active', 'open', 'done', 'superseded')",
     "status IN ('active', 'open', 'done', 'superseded', 'rejected')"),
)
# SQLite cannot alter a CHECK: the table is rebuilt, and named checks are not carried over by
# the rebuild, so the unchanged ones are listed here.
SQLITE_KEEP = {
    "memory_links": (("ck_memory_link_not_self", "from_fact_id <> to_fact_id"),),
    "memory_facts": (
        ("ck_memory_fact_type",
         "fact_type IN ('client_statement', 'lawyer_opinion', 'deadline_todo', 'document')"),
        ("ck_memory_fact_speaker_role", "speaker_role IN ('client', 'lawyer', 'assistant', 'unknown')"),
        ("ck_memory_fact_quote_span", "quote_end > quote_start AND quote_start >= 0"),
    ),
}


def _checks(side: int) -> None:
    for table, name, *cond in CHECKS:
        if op.get_bind().dialect.name == "sqlite":
            keep = [sa.CheckConstraint(c, name=n) for n, c in SQLITE_KEEP[table]]
            with op.batch_alter_table(table, recreate="always",
                                      table_args=(*keep, sa.CheckConstraint(cond[side], name=name))):
                pass
        else:
            op.drop_constraint(name, table, type_="check")
            op.create_check_constraint(name, table, cond[side])


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("memory_links", sa.Column(name, type_, nullable=True))
    _checks(1)


def downgrade() -> None:
    op.execute("DELETE FROM memory_links WHERE relation <> 'supersedes'")
    op.execute("UPDATE memory_facts SET status = CASE WHEN fact_type = 'deadline_todo' THEN 'open' "
               "ELSE 'active' END WHERE status = 'rejected'")
    _checks(0)
    for name, _ in reversed(COLUMNS):
        op.drop_column("memory_links", name)
