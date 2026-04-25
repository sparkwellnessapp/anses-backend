"""Admin semester management routes."""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import get_session
from app.errors import ConflictError, NotFoundError, ValidationError
from app.models import PublicCertificate, Semester
from app.schemas.semester import (
    SemesterCreate,
    SemesterResponse,
    SemesterUpdate,
)
from app.services.semester_service import SemesterService

router = APIRouter(
    prefix="/api/admin/semesters",
    tags=["admin", "semesters"],
    dependencies=[Depends(require_admin)],
)


def _to_response(sem: Semester, certificate_count: int) -> SemesterResponse:
    """Build a SemesterResponse from an ORM row + the count.

    Computed via the caller so list endpoints can JOIN once instead of
    issuing N+1 COUNT queries.
    """
    return SemesterResponse(
        id=sem.id,
        label=sem.label,
        start_date=sem.start_date,
        end_date=sem.end_date,
        status=sem.status,
        is_visible=sem.is_visible,
        drive_folder_id=sem.drive_folder_id,
        certificate_count=certificate_count,
        created_at=sem.created_at,
        updated_at=sem.updated_at,
    )


@router.get("", response_model=list[SemesterResponse])
async def list_semesters(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[SemesterResponse]:
    """List all semesters with their certificate counts.

    Single SQL statement: LEFT JOIN + GROUP BY. LEFT JOIN ensures
    semesters with zero certificates still appear (count=0).
    """
    stmt = (
        select(Semester, func.count(PublicCertificate.id))
        .outerjoin(
            PublicCertificate,
            PublicCertificate.semester_id == Semester.id,
        )
        .group_by(Semester.id)
        .order_by(Semester.start_date.desc())
    )
    result = await session.execute(stmt)
    return [_to_response(sem, count) for sem, count in result.all()]


@router.get("/{semester_id}", response_model=SemesterResponse)
async def get_semester(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SemesterResponse:
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    count_stmt = select(func.count(PublicCertificate.id)).where(
        PublicCertificate.semester_id == semester_id
    )
    count = (await session.execute(count_stmt)).scalar_one()

    return _to_response(sem, count)


@router.post("", response_model=SemesterResponse, status_code=status.HTTP_201_CREATED)
async def create_semester(
    body: SemesterCreate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SemesterResponse:
    """Create a new semester. Triggers lifecycle transitions on prior semesters.

    The SemesterService owns the transition logic (demote previous
    active, hard-delete two-cycles-back). This handler is a thin shell.
    """
    service = SemesterService(session=session)
    try:
        sem = await service.create_with_lifecycle(
            id=body.id,
            label=body.label,
            start_date=body.start_date,
            end_date=body.end_date,
            drive_folder_id=body.drive_folder_id,
        )
    except ValueError as exc:
        # Service raises ValueError for both "already exists" and "bad
        # date range" — discriminate by message.
        msg = str(exc)
        if "already exists" in msg:
            raise ConflictError(msg, code="semester_exists")
        raise ValidationError(msg)

    return _to_response(sem, certificate_count=0)


@router.patch("/{semester_id}", response_model=SemesterResponse)
async def update_semester(
    semester_id: str,
    body: SemesterUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SemesterResponse:
    """Mutate a semester's label / status / is_visible / drive_folder_id.

    Only fields explicitly set in the body are applied. We don't go
    through the SemesterService here because these mutations don't
    advance the lifecycle state machine — they're administrative edits.
    """
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(sem, field, value)

    await session.commit()
    await session.refresh(sem)

    count_stmt = select(func.count(PublicCertificate.id)).where(
        PublicCertificate.semester_id == semester_id
    )
    count = (await session.execute(count_stmt)).scalar_one()

    return _to_response(sem, count)


@router.delete("/{semester_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_semester(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Hard-delete a semester (admin-initiated).

    Marks status='deleted', removes all public_certificates rows, and
    deletes all GCS objects under public/{semester_id}/. Audit row
    remains.
    """
    service = SemesterService(session=session)
    try:
        await service.delete(semester_id)
    except ValueError as exc:
        raise NotFoundError(str(exc))
