"""Shared pytest fixtures.

In-memory SQLite is used for service-layer tests. This is a deliberate
trade-off: most service logic is pure relational, and SQLite exercises
it in milliseconds without any setup. Postgres-specific features
(JSONB, gen_random_uuid) are either avoided in test paths or replaced
via the adapter layer below.

For true Postgres-integration tests (e.g., verifying the migration,
testing ENUM behavior), use a real Postgres — those tests live in
tests/integration/ and are run against the local Cloud SQL Auth Proxy.
"""

from collections.abc import AsyncIterator

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.models import Base, PublicCertificate, Semester


# Tables needed by the SemesterService test suite. We create only this
# subset (not Base.metadata.create_all) because other tables in the
# metadata — notably import_jobs — use Postgres-specific server defaults
# like gen_random_uuid() that SQLite cannot parse. Those tables are
# exercised by Postgres-backed integration tests instead.
_TABLES_FOR_UNIT_TESTS = [Semester.__table__, PublicCertificate.__table__]


@pytest_asyncio.fixture
async def engine() -> AsyncIterator:
    """Fresh in-memory SQLite engine per test.

    StaticPool + a shared in-memory DB URI keeps the same connection
    alive for the duration of the test, so table state persists across
    multiple sessions opened in the same test.
    """
    eng = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    async with eng.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn, tables=_TABLES_FOR_UNIT_TESTS
            )
        )

    yield eng

    await eng.dispose()


@pytest_asyncio.fixture
async def session(engine) -> AsyncIterator[AsyncSession]:
    """A fresh async session bound to the per-test engine."""
    SessionLocal = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with SessionLocal() as session:
        yield session
