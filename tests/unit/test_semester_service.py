"""Unit tests for SemesterService lifecycle state machine.

Uses in-memory SQLite (from conftest) and a fake GCS prefix deleter,
so no real infra is touched. The fake records its calls so tests can
assert which GCS prefixes would have been deleted.
"""

from __future__ import annotations

from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models import PublicCertificate, Semester
from app.services.semester_service import SemesterService


class FakeGCSDeleter:
    """Records prefixes passed to it; returns a configurable deleted count."""

    def __init__(self, deleted_per_call: int = 0) -> None:
        self.calls: list[str] = []
        self.deleted_per_call = deleted_per_call
        self.should_raise: Exception | None = None

    def __call__(self, prefix: str) -> int:
        self.calls.append(prefix)
        if self.should_raise is not None:
            raise self.should_raise
        return self.deleted_per_call


@pytest_asyncio.fixture
async def deleter() -> FakeGCSDeleter:
    return FakeGCSDeleter()


@pytest_asyncio.fixture
async def service(session, deleter) -> SemesterService:
    return SemesterService(session=session, gcs_prefix_deleter=deleter)


# --- Helpers ---------------------------------------------------------


async def _insert_semester(
    session,
    *,
    id: str,
    start: date,
    end: date,
    status: str = "active",
    is_visible: bool = True,
) -> Semester:
    """Insert a semester directly, bypassing the lifecycle state machine.

    Used to arrange preconditions for tests that want a specific
    historical state without triggering transitions.
    """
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


async def _fetch_semester(session, id: str) -> Semester | None:
    return await session.get(Semester, id)


async def _count_certificates(session, semester_id: str) -> int:
    result = await session.execute(
        select(PublicCertificate).where(PublicCertificate.semester_id == semester_id)
    )
    return len(result.scalars().all())


# --- create_with_lifecycle: bootstrap -------------------------------


class TestCreateWithLifecycleBootstrap:
    """When no previous semester exists (bootstrap case)."""

    @pytest.mark.asyncio
    async def test_creates_first_semester_as_active(
        self, service: SemesterService, session
    ) -> None:
        sem = await service.create_with_lifecycle(
            id="2026-S1",
            label="I Semestre 2026",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        assert sem.id == "2026-S1"
        assert sem.status == "active"
        assert sem.is_visible is True

        # And it's persisted
        loaded = await _fetch_semester(session, "2026-S1")
        assert loaded is not None
        assert loaded.status == "active"

    @pytest.mark.asyncio
    async def test_no_gcs_deletion_on_bootstrap(
        self, service: SemesterService, deleter: FakeGCSDeleter
    ) -> None:
        await service.create_with_lifecycle(
            id="2026-S1",
            label="I",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )
        # No prior semester → nothing to delete
        assert deleter.calls == []


# --- create_with_lifecycle: one prior semester ----------------------


class TestCreateWithLifecycleSecondSemester:
    """When exactly one prior active semester exists, it gets demoted."""

    @pytest.mark.asyncio
    async def test_demotes_previous_active(
        self, service: SemesterService, session
    ) -> None:
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        await service.create_with_lifecycle(
            id="2026-S2",
            label="II Semestre 2026",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 12, 31),
        )

        s1 = await _fetch_semester(session, "2026-S1")
        s2 = await _fetch_semester(session, "2026-S2")
        assert s1 is not None and s1.status == "inactive"
        assert s2 is not None and s2.status == "active"

    @pytest.mark.asyncio
    async def test_no_gcs_deletion_when_only_one_prior(
        self, service: SemesterService, session, deleter: FakeGCSDeleter
    ) -> None:
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        await service.create_with_lifecycle(
            id="2026-S2",
            label="II",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 12, 31),
        )

        # No semester two-cycles-back exists; nothing to delete
        assert deleter.calls == []


# --- create_with_lifecycle: full three-semester chain ---------------


class TestCreateWithLifecycleFullChain:
    """When prior + pre-prior exist: demote + hard-delete."""

    @pytest.mark.asyncio
    async def test_demotes_previous_and_hard_deletes_pre_previous(
        self, service: SemesterService, session, deleter: FakeGCSDeleter
    ) -> None:
        # Arrange: pre-previous is already inactive, previous is active
        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
        )
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        # Act: import 2026-S2
        await service.create_with_lifecycle(
            id="2026-S2",
            label="II Semestre 2026",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 12, 31),
        )

        # Assert: 2026-S1 demoted, 2025-S2 marked deleted, 2026-S2 active
        s25_2 = await _fetch_semester(session, "2025-S2")
        s26_1 = await _fetch_semester(session, "2026-S1")
        s26_2 = await _fetch_semester(session, "2026-S2")
        assert s25_2 is not None and s25_2.status == "deleted"
        assert s26_1 is not None and s26_1.status == "inactive"
        assert s26_2 is not None and s26_2.status == "active"

        # And GCS deletion was invoked on the right prefix
        assert deleter.calls == ["public/2025-S2/"]

    @pytest.mark.asyncio
    async def test_cascades_public_certificates_when_deleting(
        self, service: SemesterService, session, deleter: FakeGCSDeleter
    ) -> None:
        # Arrange: pre-previous has certificates, previous is active
        pre_prev = await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
        )
        session.add(
            PublicCertificate(
                semester_id=pre_prev.id,
                dni="12345678",
                gcs_path="public/2025-S2/12345678.pdf",
                source="import",
                file_size=150_000,
            )
        )
        session.add(
            PublicCertificate(
                semester_id=pre_prev.id,
                dni="87654321",
                gcs_path="public/2025-S2/87654321.pdf",
                source="import",
                file_size=160_000,
            )
        )
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )
        await session.commit()

        assert await _count_certificates(session, "2025-S2") == 2

        # Act
        await service.create_with_lifecycle(
            id="2026-S2",
            label="II",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 12, 31),
        )

        # Assert
        assert await _count_certificates(session, "2025-S2") == 0


# --- create_with_lifecycle: error handling --------------------------


class TestCreateWithLifecycleReuse:
    """Re-creating a semester whose id has status='deleted'."""

    @pytest.mark.asyncio
    async def test_reuse_deleted_id_succeeds(
        self, service: SemesterService, session
    ) -> None:
        deleted = await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="deleted",
        )
        assert deleted is not None

        sem = await service.create_with_lifecycle(
            id="2026-S1",
            label="I Semestre 2026 (recreated)",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        assert sem.id == "2026-S1"
        assert sem.status == "active"
        assert sem.label == "I Semestre 2026 (recreated)"

    @pytest.mark.asyncio
    async def test_reuse_deleted_id_demotes_existing_active(
        self, service: SemesterService, session
    ) -> None:
        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="active",
        )
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="deleted",
        )

        await service.create_with_lifecycle(
            id="2026-S1",
            label="I Semestre 2026 (recreated)",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        s25_2 = await _fetch_semester(session, "2025-S2")
        s26_1 = await _fetch_semester(session, "2026-S1")
        assert s25_2 is not None and s25_2.status == "inactive"
        assert s26_1 is not None and s26_1.status == "active"

    @pytest.mark.asyncio
    async def test_reuse_does_not_allow_active_id(
        self, service: SemesterService, session
    ) -> None:
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        with pytest.raises(ValueError, match="already exists"):
            await service.create_with_lifecycle(
                id="2026-S1",
                label="duplicate",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 6, 30),
            )

    @pytest.mark.asyncio
    async def test_reuse_does_not_allow_inactive_id(
        self, service: SemesterService, session
    ) -> None:
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="inactive",
        )

        with pytest.raises(ValueError, match="already exists"):
            await service.create_with_lifecycle(
                id="2026-S1",
                label="duplicate",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 6, 30),
            )


class TestCreateWithLifecycleErrors:
    @pytest.mark.asyncio
    async def test_rejects_invalid_date_range(
        self, service: SemesterService
    ) -> None:
        with pytest.raises(ValueError, match="end_date"):
            await service.create_with_lifecycle(
                id="2026-S1",
                label="I",
                start_date=date(2026, 6, 30),
                end_date=date(2026, 1, 1),
            )

    @pytest.mark.asyncio
    async def test_rejects_duplicate_id(
        self, service: SemesterService, session
    ) -> None:
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
        )

        with pytest.raises(ValueError, match="already exists"):
            await service.create_with_lifecycle(
                id="2026-S1",
                label="Duplicate",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 6, 30),
            )

    @pytest.mark.asyncio
    async def test_gcs_failure_during_age_out_does_not_abort_creation(
        self, session, deleter: FakeGCSDeleter
    ) -> None:
        """Lifecycle contract per Q1(b): GCS failure on hard-delete is
        best-effort. The new semester creation and demotion still succeed."""
        deleter.should_raise = RuntimeError("GCS is down")

        service = SemesterService(session=session, gcs_prefix_deleter=deleter)

        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
        )
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        # Should not raise
        await service.create_with_lifecycle(
            id="2026-S2",
            label="II",
            start_date=date(2026, 7, 1),
            end_date=date(2026, 12, 31),
        )

        # Primary invariants hold
        s26_1 = await _fetch_semester(session, "2026-S1")
        s26_2 = await _fetch_semester(session, "2026-S2")
        assert s26_1 is not None and s26_1.status == "inactive"
        assert s26_2 is not None and s26_2.status == "active"


# --- create_with_lifecycle: out-of-order imports --------------------


class TestCreateWithLifecycleOutOfOrder:
    """Creating a semester while another active one exists always demotes it."""

    @pytest.mark.asyncio
    async def test_retroactive_import_demotes_existing_active(
        self, service: SemesterService, session
    ) -> None:
        """If 2026-S2 already exists as active and we import 2026-S1
        retroactively, 2026-S2 is demoted — the unique index enforces
        at-most-one-active, so the date of the existing semester is
        irrelevant; it must be demoted to make room."""
        await _insert_semester(
            session,
            id="2026-S2",
            start=date(2026, 7, 1),
            end=date(2026, 12, 31),
            status="active",
        )

        await service.create_with_lifecycle(
            id="2026-S1",
            label="I Semestre 2026 (retroactive)",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 6, 30),
        )

        s26_1 = await _fetch_semester(session, "2026-S1")
        s26_2 = await _fetch_semester(session, "2026-S2")
        assert s26_1 is not None and s26_1.status == "active"
        assert s26_2 is not None and s26_2.status == "inactive"


# --- delete ---------------------------------------------------------


class TestDelete:
    @pytest.mark.asyncio
    async def test_marks_semester_deleted_and_removes_certificates(
        self, service: SemesterService, session, deleter: FakeGCSDeleter
    ) -> None:
        sem = await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
        )
        session.add(
            PublicCertificate(
                semester_id=sem.id,
                dni="12345678",
                gcs_path="public/2026-S1/12345678.pdf",
                source="import",
                file_size=150_000,
            )
        )
        await session.commit()

        await service.delete("2026-S1")

        reloaded = await _fetch_semester(session, "2026-S1")
        assert reloaded is not None
        assert reloaded.status == "deleted"
        assert await _count_certificates(session, "2026-S1") == 0
        assert deleter.calls == ["public/2026-S1/"]

    @pytest.mark.asyncio
    async def test_delete_missing_semester_raises(
        self, service: SemesterService
    ) -> None:
        with pytest.raises(ValueError, match="does not exist"):
            await service.delete("nonexistent")

    @pytest.mark.asyncio
    async def test_gcs_failure_on_delete_does_not_abort_db_changes(
        self, session, deleter: FakeGCSDeleter
    ) -> None:
        """GCS cleanup is best-effort; DB state changes still commit."""
        deleter.should_raise = RuntimeError("GCS down")
        service = SemesterService(session=session, gcs_prefix_deleter=deleter)

        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
        )

        # Should not raise
        await service.delete("2026-S1")

        reloaded = await _fetch_semester(session, "2026-S1")
        assert reloaded is not None
        assert reloaded.status == "deleted"


# --- delete: active-semester cascade --------------------------------


async def _insert_cert(
    session,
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
        file_size=100_000,
        is_visible=is_visible,
    )
    session.add(cert)
    await session.commit()
    return cert


async def _fetch_cert_visibility(session, semester_id: str) -> list[bool]:
    result = await session.execute(
        select(PublicCertificate).where(PublicCertificate.semester_id == semester_id)
    )
    return [c.is_visible for c in result.scalars().all()]


class TestDeleteActiveSemester:
    """Cascade-on-active-delete: promote previous, flip certs."""

    @pytest.mark.asyncio
    async def test_delete_active_with_previous_promotes_it(
        self, service: SemesterService, session, deleter: FakeGCSDeleter
    ) -> None:
        # Arrange
        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
            is_visible=False,
        )
        await _insert_cert(session, semester_id="2025-S2", dni="11111111", is_visible=False)
        await _insert_cert(session, semester_id="2025-S2", dni="22222222", is_visible=False)
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )
        await _insert_cert(session, semester_id="2026-S1", dni="33333333")

        # Act
        promoted_id = await service.delete("2026-S1")

        # Assert: deleted semester
        s26_1 = await _fetch_semester(session, "2026-S1")
        assert s26_1 is not None and s26_1.status == "deleted"
        assert await _count_certificates(session, "2026-S1") == 0
        assert "public/2026-S1/" in deleter.calls

        # Assert: promoted semester
        assert promoted_id == "2025-S2"
        s25_2 = await _fetch_semester(session, "2025-S2")
        assert s25_2 is not None and s25_2.status == "active"
        assert s25_2.is_visible is True
        assert all(await _fetch_cert_visibility(session, "2025-S2"))

    @pytest.mark.asyncio
    async def test_delete_active_no_previous_zero_active_state(
        self, service: SemesterService, session
    ) -> None:
        # Arrange: only semester in the system
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        # Act
        promoted_id = await service.delete("2026-S1")

        # Assert: no promotion, zero-active state
        assert promoted_id is None
        s26_1 = await _fetch_semester(session, "2026-S1")
        assert s26_1 is not None and s26_1.status == "deleted"

        # No active semesters remain
        result = await session.execute(
            select(Semester).where(Semester.status == "active")
        )
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_delete_non_active_no_cascade(
        self, service: SemesterService, session
    ) -> None:
        # Arrange: active S2 + inactive S1 with certs
        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
            is_visible=False,
        )
        await _insert_cert(session, semester_id="2025-S2", dni="11111111", is_visible=False)
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        # Act: delete the INACTIVE semester
        promoted_id = await service.delete("2025-S2")

        # Assert: no promotion
        assert promoted_id is None
        s26_1 = await _fetch_semester(session, "2026-S1")
        assert s26_1 is not None and s26_1.status == "active"
        # S1 certs untouched (there were none; S2 certs were deleted normally)
        assert await _count_certificates(session, "2026-S1") == 0

    @pytest.mark.asyncio
    async def test_delete_active_previous_has_is_visible_true_certs_still_flip(
        self, service: SemesterService, session
    ) -> None:
        """If candidate semester.is_visible is already True but its certs
        are is_visible=False, the direct bulk UPDATE must still fire."""
        # Arrange: inactive S1, is_visible=True at semester level (admin toggle),
        # but certs are individually hidden
        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
            is_visible=True,  # semester toggle on, but certs hidden
        )
        await _insert_cert(session, semester_id="2025-S2", dni="11111111", is_visible=False)
        await _insert_cert(session, semester_id="2025-S2", dni="22222222", is_visible=False)
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        # Act
        promoted_id = await service.delete("2026-S1")

        # Assert: all certs flipped despite semester.is_visible already being True
        assert promoted_id == "2025-S2"
        assert all(await _fetch_cert_visibility(session, "2025-S2"))

    @pytest.mark.asyncio
    async def test_delete_already_deleted_no_op(
        self, service: SemesterService, session, deleter: FakeGCSDeleter
    ) -> None:
        """Deleting an already-deleted semester is an idempotent no-op."""
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="deleted",
        )

        promoted_id = await service.delete("2026-S1")

        assert promoted_id is None
        # GCS was never called — no redundant cleanup
        assert deleter.calls == []

    @pytest.mark.asyncio
    async def test_delete_active_previous_already_fully_visible(
        self, service: SemesterService, session
    ) -> None:
        """Promote when candidate semester and all its certs are already
        is_visible=True — must succeed without errors, no regressions."""
        await _insert_semester(
            session,
            id="2025-S2",
            start=date(2025, 7, 1),
            end=date(2025, 12, 31),
            status="inactive",
            is_visible=True,
        )
        await _insert_cert(session, semester_id="2025-S2", dni="11111111", is_visible=True)
        await _insert_cert(session, semester_id="2025-S2", dni="22222222", is_visible=True)
        await _insert_semester(
            session,
            id="2026-S1",
            start=date(2026, 1, 1),
            end=date(2026, 6, 30),
            status="active",
        )

        promoted_id = await service.delete("2026-S1")

        assert promoted_id == "2025-S2"
        s25_2 = await _fetch_semester(session, "2025-S2")
        assert s25_2 is not None and s25_2.status == "active"
        assert s25_2.is_visible is True
        assert all(await _fetch_cert_visibility(session, "2025-S2"))
