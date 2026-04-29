"""Tests for the public lookup query predicate (new visibility model).

Tests the WHERE clause from lookup_by_dni in isolation — no HTTP, no GCS,
no signed URL generation. The predicate under test is:

    semester.status = 'active'
    AND certificate.is_visible = TRUE

semester.is_visible is explicitly NOT part of the predicate. The test
matrix below covers every combination that matters, including the
override case (sem hidden, cert visible → cert IS returned) that
motivated the model change.

Why test at the SQLAlchemy level rather than via HTTP?
The existing test suite tests service and query logic directly against
in-memory SQLite. Adding HTTP-level tests here would require mocking
auth + GCS signed URLs for every test. The predicate change is purely
in the WHERE clause; testing the query is sufficient.
"""

from __future__ import annotations

from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PublicCertificate, Semester


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _insert_semester(
    session: AsyncSession,
    *,
    id: str = "2026-S1",
    status: str = "active",
    is_visible: bool = True,
) -> Semester:
    sem = Semester(
        id=id,
        label=f"Test {id}",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 6, 30),
        status=status,
        is_visible=is_visible,
    )
    session.add(sem)
    await session.commit()
    return sem


async def _insert_cert(
    session: AsyncSession,
    *,
    semester_id: str,
    dni: str = "12345678",
    is_visible: bool = True,
) -> PublicCertificate:
    cert = PublicCertificate(
        semester_id=semester_id,
        dni=dni,
        gcs_path=f"public/{semester_id}/{dni}.pdf",
        source="import",
        is_visible=is_visible,
        file_size=150_000,
    )
    session.add(cert)
    await session.commit()
    return cert


def _lookup(dni: str):
    """The exact WHERE clause from lookup_by_dni after the refactor."""
    return (
        select(PublicCertificate, Semester)
        .join(Semester, PublicCertificate.semester_id == Semester.id)
        .where(
            PublicCertificate.dni == dni,
            PublicCertificate.is_visible.is_(True),
            Semester.status == "active",
        )
    )


async def _lookup_count(session: AsyncSession, dni: str = "12345678") -> int:
    rows = (await session.execute(_lookup(dni))).all()
    return len(rows)


# ---------------------------------------------------------------------------
# Predicate matrix
# ---------------------------------------------------------------------------


class TestPublicLookupPredicate:
    @pytest.mark.asyncio
    async def test_sem_visible_cert_visible_active__found(self, session: AsyncSession) -> None:
        """Classic case: everything on → cert returned."""
        sem = await _insert_semester(session, status="active", is_visible=True)
        await _insert_cert(session, semester_id=sem.id, is_visible=True)
        assert await _lookup_count(session) == 1

    @pytest.mark.asyncio
    async def test_sem_visible_cert_hidden_active__empty(self, session: AsyncSession) -> None:
        """Cert hidden → empty, regardless of semester visibility."""
        sem = await _insert_semester(session, status="active", is_visible=True)
        await _insert_cert(session, semester_id=sem.id, is_visible=False)
        assert await _lookup_count(session) == 0

    @pytest.mark.asyncio
    async def test_sem_hidden_cert_visible_active__found(self, session: AsyncSession) -> None:
        """KEY override case: semester is_visible=False, cert is_visible=True.

        Under the NEW model this cert IS returned — semester.is_visible
        is not a lookup filter, only a cascade trigger.
        Under the OLD model (AND semester.is_visible) this would be empty.
        """
        sem = await _insert_semester(session, status="active", is_visible=False)
        await _insert_cert(session, semester_id=sem.id, is_visible=True)
        assert await _lookup_count(session) == 1

    @pytest.mark.asyncio
    async def test_sem_hidden_cert_hidden_active__empty(self, session: AsyncSession) -> None:
        """Both hidden → empty."""
        sem = await _insert_semester(session, status="active", is_visible=False)
        await _insert_cert(session, semester_id=sem.id, is_visible=False)
        assert await _lookup_count(session) == 0

    @pytest.mark.asyncio
    async def test_sem_visible_cert_visible_inactive__empty(self, session: AsyncSession) -> None:
        """Inactive semester → empty regardless of cert visibility."""
        sem = await _insert_semester(session, status="inactive", is_visible=True)
        await _insert_cert(session, semester_id=sem.id, is_visible=True)
        assert await _lookup_count(session) == 0

    @pytest.mark.asyncio
    async def test_sem_visible_cert_visible_deleted__empty(self, session: AsyncSession) -> None:
        """Deleted semester → empty."""
        sem = await _insert_semester(session, status="deleted", is_visible=True)
        await _insert_cert(session, semester_id=sem.id, is_visible=True)
        assert await _lookup_count(session) == 0
