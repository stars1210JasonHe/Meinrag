"""Async database engine and session factory."""
import logging

from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.pool import StaticPool


def create_engine_and_session(database_url: str, echo: bool = False, hide_parameters: bool = True):
    """Create async engine and session factory.

    Auto-detects SQLite vs PostgreSQL from the URL and applies
    the appropriate pool configuration.

    hide_parameters=True (the default, app-wide): bound parameters are never rendered
    into echo/debug log lines or into exception messages ("[parameters: ...]"). They
    carry verbatim user content -- client memory session text above all -- and
    exception strings end up in logs. Statements are still echoed when echo=True.
    It also raises the `aiosqlite` driver logger to INFO (process-wide): at DEBUG that
    logger prints every call WITH its arguments ("executing ... ('<text>',)"), which
    hide_parameters does not reach, and LOG_LEVEL=debug puts the root logger at DEBUG.

    Returns (engine, session_factory) tuple.
    """
    is_sqlite = database_url.startswith("sqlite")
    if hide_parameters:
        aiosqlite_log = logging.getLogger("aiosqlite")
        if aiosqlite_log.getEffectiveLevel() < logging.INFO:
            aiosqlite_log.setLevel(logging.INFO)

    engine_kwargs = {"echo": echo, "hide_parameters": hide_parameters}
    if is_sqlite:
        engine_kwargs["poolclass"] = StaticPool
        engine_kwargs["connect_args"] = {"check_same_thread": False}
    else:
        engine_kwargs["pool_size"] = 5
        engine_kwargs["max_overflow"] = 10

    engine = create_async_engine(database_url, **engine_kwargs)
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    return engine, session_factory
