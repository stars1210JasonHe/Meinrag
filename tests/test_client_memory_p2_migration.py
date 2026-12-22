"""Migrations b5e8c4d2f7a9 + d2f4a6c8e0b1 (client memory P2, link runs): upgrade -> downgrade -> upgrade on SQLite,
and the migrated schema matches the ORM.

The repository's FULL chain cannot run on SQLite (an older revision uses a
PostgreSQL-only ALTER COLUMN), so this builds the pre-P2 schema from the ORM, stamps it
at a7d3e9f1c2b4, and runs only the P2 revision. The full chain on PostgreSQL is a NAS
test: `alembic upgrade head`, `alembic downgrade a7d3e9f1c2b4`, `alembic upgrade head`.
"""
from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.db.models import Base

REPO = Path(__file__).resolve().parents[1]
P2 = {"memory_facts", "memory_entities", "memory_fact_entities", "memory_links",
      "memory_extraction_runs", "memory_link_runs"}
REV, DOWN = "b5e8c4d2f7a9", "a7d3e9f1c2b4"
HEAD, RUNS = "f6b8d0e2a4c3", "d2f4a6c8e0b1"


def _cfg() -> Config:
    # No ini file: env.py would otherwise run logging.fileConfig, which disables every
    # existing logger in the test process.
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO / "alembic"))
    return cfg


def _tables(url) -> set[str]:
    eng = sa.create_engine(url)
    try:
        return set(sa.inspect(eng).get_table_names())
    finally:
        eng.dispose()


def test_single_head_and_parent():
    script = ScriptDirectory.from_config(_cfg())
    assert script.get_heads() == [HEAD]
    assert script.get_revision(HEAD).down_revision == RUNS
    assert script.get_revision(RUNS).down_revision == REV
    assert script.get_revision(REV).down_revision == DOWN


def test_upgrade_downgrade_upgrade(tmp_path, monkeypatch):
    path = (tmp_path / "mig.db").as_posix()
    sync_url, async_url = f"sqlite:///{path}", f"sqlite+aiosqlite:///{path}"
    eng = sa.create_engine(sync_url)
    Base.metadata.create_all(eng, tables=[t for t in Base.metadata.sorted_tables if t.name not in P2])
    eng.dispose()
    pre = _tables(sync_url)
    assert "memory_sessions" in pre and not (P2 & pre)

    monkeypatch.setenv("DATABASE_URL", async_url)
    cfg = _cfg()
    command.stamp(cfg, DOWN)
    command.upgrade(cfg, "head")
    assert P2 <= _tables(sync_url)
    _assert_matches_orm(sync_url)

    command.downgrade(cfg, DOWN)
    after_down = _tables(sync_url)
    assert not (P2 & after_down)
    assert after_down == pre | {"alembic_version"}          # nothing else touched

    command.upgrade(cfg, "head")
    assert P2 <= _tables(sync_url)
    _assert_matches_orm(sync_url)


def _assert_matches_orm(url):
    eng = sa.create_engine(url)
    try:
        insp = sa.inspect(eng)
        for name in sorted(P2):
            orm = Base.metadata.tables[name]
            cols = {c["name"]: c for c in insp.get_columns(name)}
            assert set(cols) == {c.name for c in orm.columns}, name
            for c in orm.columns:
                assert cols[c.name]["nullable"] == c.nullable, (name, c.name)
            fks = {(tuple(fk["constrained_columns"]), fk["referred_table"], fk["options"].get("ondelete"))
                   for fk in insp.get_foreign_keys(name)}
            orm_fks = {((fk.parent.name,), fk.column.table.name, fk.ondelete)
                       for fk in orm.foreign_keys}
            assert fks == orm_fks, name
            idx = {i["name"] for i in insp.get_indexes(name)}
            assert {i.name for i in orm.indexes} <= idx, name
            checks = {c["name"] for c in insp.get_check_constraints(name)}
            orm_checks = {c.name for c in orm.constraints if isinstance(c, sa.CheckConstraint)}
            assert orm_checks <= checks, name
    finally:
        eng.dispose()
