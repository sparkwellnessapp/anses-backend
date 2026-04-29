"""Tests for the is_visible cascade in the semester lifecycle path.

The cascade logic lives in apply_semester_visibility_change (services/visibility.py)
and is called from two places:
  - update_semester PATCH handler  (tested in test_semester_cascade.py)
  - SemesterService.create_with_lifecycle  (tested here)

When create_with_lifecycle demotes a previous active semester to 'inactive',
it must also cascade is_visible=False to every cert in that semester, in the
same DB transaction. This file proves that invariant.
"""
from __future__ import annotations

from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PublicCertificate, Semester
from app.services.semester_service import SemesterService


# ---------------------------------------------------------------------------
# Fake GCS deleter (same pattern as test_semester_service.py)
# ---------------------------------------------------------------------------


class FakeGCSDeleter:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, prefix: str) -> int:
        self.calls.append(prefix)
        return 0


@pytest_asyncio.fixture
async def deleter() -> FakeGCSDeleter:
    return FakeGCSDeleter()


@pytest_asyncio.fixture
async def service(session: AsyncSession, deleter: FakeGCSDeleter) -> SemesterService:
    return SemesterService(session=session, gcs_prefix_deleter=deleter)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _insert_semester(
    session: AsyncSession,
    *,
    id: str,
    start: date,
    end: date,
    status: str = "active",
    is_visible: bool = True,
) -> Semester:
    sem = Semester(
        id=id,
        label=f"Test {id}",
        start_date=start,
        end_date=end,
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
    dni: str,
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


async def _cert_visibilities(session: AsyncSession, semester_id: str) -> list[bool]:
    rows = (
        await session.execute(
            select(PublicCertificate.is_visible)
            .where(PublicCertificate.semester_id == semester_id)
            .order_by(PublicCertificate.dni)
        )
    ).scalars().all()
    return list(rows)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestLifecycleDemotionCascade:
    @pytest.mark.asyncio
    async def test_demotion_cascades_certs_to_hidden(
        self, service: SemesterService, session: AsyncSession
    ) -> None:
        """Core invariant: demoting a semester cascades is_visible=False to its certs."""
        prev = await _insert_semester(
            session, id="2025-S2",
            start=date(2025, 7, 1), end=date(2025, 12, 31),
            status="active", is_visible=True,
        )
        for dni in ["12345678", "87654321", "11111111"]:
            await _insert_cert(session, semester_id=prev.id, dni=dni, is_visible=True)

        await service.create_with_lifecycle(
            id="2026-S1",
            label="I Semestre 2026",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        await session.refresh(prev)
        assert prev.status == "inactive"
        assert prev.is_visible is False
        assert await _cert_visibilities(session, prev.id) == [False, False, False]

    @pytest.mark.asyncio
    async def test_new_semester_is_visible_true(
        self, service: SemesterService, session: AsyncSession
    ) -> None:
        """The newly created semester always starts with is_visible=True."""
        await _insert_semester(
            session, id="2025-S2",
            start=date(2025, 7, 1), end=date(2025, 12, 31),
        )

        new_sem = await service.create_with_lifecycle(
            id="2026-S1",
            label="I",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        assert new_sem.is_visible is True

    @pytest.mark.asyncio
    async def test_demotion_no_certs_is_safe(
        self, service: SemesterService, session: AsyncSession
    ) -> None:
        """Demoting a semester with zero certs cascades 0 rows without error."""
        await _insert_semester(
            session, id="2025-S2",
            start=date(2025, 7, 1), end=date(2025, 12, 31),
        )

        # Should not raise; cascade affects 0 rows
        await service.create_with_lifecycle(
            id="2026-S1",
            label="I",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        prev = await session.get(Semester, "2025-S2")
        assert prev is not None
        assert prev.status == "inactive"
        assert prev.is_visible is False

    @pytest.mark.asyncio
    async def test_bootstrap_no_cascade(
        self, service: SemesterService, session: AsyncSession
    ) -> None:
        """Bootstrap case: no previous semester → no cascade, no error."""
        new_sem = await service.create_with_lifecycle(
            id="2026-S1",
            label="I",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        assert new_sem.status == "active"
        assert new_sem.is_visible is True

    @pytest.mark.asyncio
    async def test_demotion_cascade_already_hidden_is_noop(
        self, service: SemesterService, session: AsyncSession
    ) -> None:
        """If the previous semester was already is_visible=False, cascade is a no-op.

        The cert rows should be left untouched (their existing is_visible values
        preserved). This exercises the equality guard in apply_semester_visibility_change.
        """
        prev = await _insert_semester(
            session, id="2025-S2",
            start=date(2025, 7, 1), end=date(2025, 12, 31),
            status="active", is_visible=False,
        )
        # Cert was manually left visible despite hidden semester
        await _insert_cert(session, semester_id=prev.id, dni="12345678", is_visible=True)

        await service.create_with_lifecycle(
            id="2026-S1",
            label="I",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        await session.refresh(prev)
        assert prev.status == "inactive"
        # is_visible was already False — no cascade fired, cert stays as-is
        assert prev.is_visible is False
        assert await _cert_visibilities(session, prev.id) == [True]

    @pytest.mark.asyncio
    async def test_cascade_confined_to_demoted_semester(
        self, service: SemesterService, session: AsyncSession
    ) -> None:
        """Cascade on the demoted semester must not touch certs of other semesters.

        'unrelated' is a future semester (end_date > new semester's start_date) so
        the lifecycle demotion query won't select it. Its certs must stay visible.
        """
        prev = await _insert_semester(
            session, id="2025-S2",
            start=date(2025, 7, 1), end=date(2025, 12, 31),
        )
        # Future semester: end_date=2027-06-30 is NOT before 2026-01-01, so the
        # demotion lookup won't select it and it stays active and untouched.
        unrelated = await _insert_semester(
            session, id="2027-S1",
            start=date(2027, 1, 1), end=date(2027, 6, 30),
            status="active",
        )
        await _insert_cert(session, semester_id=prev.id, dni="11111111")
        await _insert_cert(session, semester_id=unrelated.id, dni="22222222")

        await service.create_with_lifecycle(
            id="2026-S1",
            label="I",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        assert await _cert_visibilities(session, prev.id) == [False]
        assert await _cert_visibilities(session, unrelated.id) == [True]
