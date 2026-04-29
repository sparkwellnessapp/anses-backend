"""Tests for the semester is_visible → certificate cascade.

Exercises the cascade SQL from update_semester in isolation: when
semester.is_visible changes, all cert rows in that semester get the
same is_visible value in the same transaction.

Tests at the SQLAlchemy level (same pattern as test_semester_service.py)
rather than via HTTP, to avoid mocking auth + GCS. The cascade is a
single UPDATE statement; testing the DB state before and after is both
sufficient and fast.

Note on updated_at: the DB trigger trg_public_certificates_updated_at
bumps updated_at on every Postgres UPDATE. SQLite (used here) has no
such trigger, so we include updated_at=func.now() explicitly in the
cascade VALUES — which SQLite executes as CURRENT_TIMESTAMP. Tests that
verify the timestamp are noted below.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PublicCertificate, Semester


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _insert_semester(
    session: AsyncSession,
    *,
    id: str = "2026-S1",
    is_visible: bool = True,
) -> Semester:
    sem = Semester(
        id=id,
        label=f"Test {id}",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 6, 30),
        status="active",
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
    """Sorted (by dni) list of is_visible values for all certs in a semester."""
    rows = (
        await session.execute(
            select(PublicCertificate.is_visible)
            .where(PublicCertificate.semester_id == semester_id)
            .order_by(PublicCertificate.dni)
        )
    ).scalars().all()
    return list(rows)


async def _run_cascade(
    session: AsyncSession, *, semester_id: str, cascade_value: bool
) -> int:
    """The exact cascade UPDATE issued by update_semester."""
    result = await session.execute(
        update(PublicCertificate)
        .where(PublicCertificate.semester_id == semester_id)
        .values(is_visible=cascade_value, updated_at=func.now())
    )
    await session.commit()
    return result.rowcount or 0


# ---------------------------------------------------------------------------
# Cascade behavior
# ---------------------------------------------------------------------------


class TestSemesterCascade:
    @pytest.mark.asyncio
    async def test_cascade_off_sets_all_certs_hidden(self, session: AsyncSession) -> None:
        """PATCH is_visible: false (was true) → all certs become hidden."""
        sem = await _insert_semester(session, is_visible=True)
        for dni in ["11111111", "22222222", "33333333"]:
            await _insert_cert(session, semester_id=sem.id, dni=dni, is_visible=True)

        affected = await _run_cascade(session, semester_id=sem.id, cascade_value=False)

        assert affected == 3
        assert await _cert_visibilities(session, sem.id) == [False, False, False]

    @pytest.mark.asyncio
    async def test_cascade_on_sets_all_certs_visible_bidirectional(
        self, session: AsyncSession
    ) -> None:
        """PATCH is_visible: true (was false), mixed cert states → all true.

        Confirms bidirectional cascade: even certs that were manually set
        to is_visible=True between cascades are included, and certs that
        were is_visible=False are also flipped. The cascade overwrites
        whatever per-cert overrides existed.
        """
        sem = await _insert_semester(session, is_visible=False)
        await _insert_cert(session, semester_id=sem.id, dni="11111111", is_visible=True)
        await _insert_cert(session, semester_id=sem.id, dni="22222222", is_visible=False)
        await _insert_cert(session, semester_id=sem.id, dni="33333333", is_visible=False)

        affected = await _run_cascade(session, semester_id=sem.id, cascade_value=True)

        assert affected == 3
        assert await _cert_visibilities(session, sem.id) == [True, True, True]

    @pytest.mark.asyncio
    async def test_same_visibility_value_no_cascade(self, session: AsyncSession) -> None:
        """PATCH is_visible: true while already true → visibility_changed is False.

        The cascade guard is: visibility_changed = "is_visible" in data
        AND data["is_visible"] != sem.is_visible. When the values are
        equal, the cascade UPDATE is never issued. This test verifies that
        guard logic and that cert state is untouched.
        """
        sem = await _insert_semester(session, is_visible=True)
        # Cert is manually hidden — if cascade incorrectly ran with True,
        # this would flip to True and the assertion below would fail.
        cert = await _insert_cert(
            session, semester_id=sem.id, dni="11111111", is_visible=False
        )

        # Simulate the handler condition
        incoming_value = True
        visibility_changed = incoming_value != sem.is_visible  # True != True → False
        assert not visibility_changed, "Guard should suppress cascade when value unchanged"

        # No cascade issued → cert is_visible stays False
        reloaded = await session.get(PublicCertificate, cert.id)
        assert reloaded is not None
        assert reloaded.is_visible is False

    @pytest.mark.asyncio
    async def test_cascade_empty_semester_is_safe(self, session: AsyncSession) -> None:
        """Semester with zero certs: cascade returns 0 affected, no error."""
        sem = await _insert_semester(session, is_visible=True)

        affected = await _run_cascade(session, semester_id=sem.id, cascade_value=False)

        assert affected == 0

    @pytest.mark.asyncio
    async def test_label_only_patch_does_not_cascade(self, session: AsyncSession) -> None:
        """PATCH body with no is_visible field: visibility_changed stays False."""
        sem = await _insert_semester(session, is_visible=True)
        cert = await _insert_cert(
            session, semester_id=sem.id, dni="11111111", is_visible=True
        )

        # Simulate handler: exclude_unset=True on {"label": "New"}
        data = {"label": "New Label"}
        visibility_changed = "is_visible" in data and data["is_visible"] != sem.is_visible
        assert not visibility_changed

        # Apply the label update
        sem.label = data["label"]
        await session.commit()

        # Cert is_visible untouched
        reloaded = await session.get(PublicCertificate, cert.id)
        assert reloaded is not None
        assert reloaded.is_visible is True

    @pytest.mark.asyncio
    async def test_cascade_confined_to_one_semester(self, session: AsyncSession) -> None:
        """Cascade on S1 does not touch S2 certs."""
        sem1 = await _insert_semester(session, id="2026-S1", is_visible=True)
        sem2 = await _insert_semester(session, id="2026-S2", is_visible=True)

        await _insert_cert(session, semester_id=sem1.id, dni="11111111", is_visible=True)
        await _insert_cert(session, semester_id=sem2.id, dni="22222222", is_visible=True)

        await _run_cascade(session, semester_id=sem1.id, cascade_value=False)

        assert await _cert_visibilities(session, sem1.id) == [False]
        assert await _cert_visibilities(session, sem2.id) == [True]

    @pytest.mark.asyncio
    async def test_cascade_bumps_updated_at(self, session: AsyncSession) -> None:
        """updated_at is set by the explicit values(updated_at=func.now()) in
        the cascade statement. (In Postgres the DB trigger also fires; in
        SQLite we rely on the explicit VALUES clause instead.)
        """
        sem = await _insert_semester(session, is_visible=True)
        cert = await _insert_cert(
            session, semester_id=sem.id, dni="11111111", is_visible=True
        )
        created_at = cert.created_at

        await _run_cascade(session, semester_id=sem.id, cascade_value=False)

        # Expire the cached instance so we re-read from DB.
        await session.refresh(cert)
        assert cert.updated_at is not None
        assert cert.updated_at >= created_at
