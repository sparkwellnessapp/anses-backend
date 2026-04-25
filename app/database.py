from collections.abc import AsyncIterator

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
    # `echo=True` for SQL debugging in local dev; off in production.
    echo=not settings.is_production,
    # Keep connections healthy across Cloud SQL's idle timeout (8h by
    # default). Ping before checkout if a connection has been idle.
    pool_pre_ping=True,
)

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
