from collections.abc import AsyncIterator

import asyncpg.exceptions
from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings

# One engine per process. SQLAlchemy pools connections internally; we do
# not need our own pool management layer. asyncpg + SQLAlchemy's default
# pool handles concurrent requests well for this workload.
engine = create_async_engine(
    settings.database_url,
    echo=not settings.is_production,
    pool_pre_ping=True,
    # Sized against Supabase's *session* pooler (port 5432), which pins one
    # server backend per client connection for that connection's lifetime.
    # Ceiling is pool_size + max_overflow per Cloud Run instance; the
    # service runs at maxScale=1, so 15 connections total.
    #
    # Do NOT point this at the transaction pooler (port 6543). There,
    # connections are multiplexed onto shared backends and asyncpg's
    # per-connection prepared-statement names (__asyncpg_stmt_80__, ...)
    # collide across clients — DuplicatePreparedStatementError. Session
    # mode is what makes the default statement caching below safe.
    pool_size=5,
    max_overflow=10,
)


@event.listens_for(engine.sync_engine, "handle_error")
def _handle_asyncpg_pgbouncer_error(context: object) -> None:
    # PgBouncer transaction mode can cause two prepared-statement errors
    # that SQLAlchemy does not classify as disconnects by default:
    #   - InvalidSQLStatementNameError  (statement evicted from backend)
    #   - DuplicatePreparedStatementError (name collision on reconnect)
    # Marking them as disconnects tells the pool to discard the bad
    # connection and transparently retry checkout with a fresh one.
    if isinstance(
        context.original_exception,  # type: ignore[union-attr]
        (
            asyncpg.exceptions.InvalidSQLStatementNameError,
            asyncpg.exceptions.DuplicatePreparedStatementError,
        ),
    ):
        context.is_disconnect = True  # type: ignore[union-attr]


# `expire_on_commit=False` is important for async: it prevents SQLAlchemy
# from trying to re-fetch attributes on committed objects after the
# session has closed, which breaks in an async context.
SessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency — yields a session that auto-closes per-request.

    Transactions are managed by the caller (or by service methods using
    `async with session.begin():`). This dependency does not auto-commit.
    """
    async with SessionLocal() as session:
        yield session
