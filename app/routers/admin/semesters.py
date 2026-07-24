"""Admin semester management routes."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import get_session
from app.errors import ConflictError, NotFoundError, ValidationError
from app.models import PublicCertificate, Semester
from app.schemas.semester import (
    SemesterCreate,
    SemesterDeleteResponse,
    SemesterResponse,
    SemesterUpdate,
)
from app.services.semester_service import SemesterService
from app.services.visibility import apply_semester_visibility_change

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
    request: Request,
    actor: Annotated[str, Depends(require_admin)],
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
            actor=actor,
            request_id=request.headers.get("x-request-id", str(uuid.uuid4())),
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
    request: Request,
    actor: Annotated[str, Depends(require_admin)],
) -> SemesterResponse:
    """Mutate a semester's label / status / is_visible / drive_folder_id.

    Only fields explicitly set in the body are applied. We don't go
    through the SemesterService here because these mutations don't
    advance the lifecycle state machine — they're administrative edits.

    When is_visible changes value, a cascade UPDATE sets the same value
    on every public_certificate row in this semester, in the same DB
    transaction. This makes cert-level visibility the sole public lookup
    filter — the semester toggle is a convenient bulk operator, not a
    hard gate. Per-cert overrides applied between cascades are deliberately
    overwritten on the next cascade.
    """
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    data = body.model_dump(exclude_unset=True)
    request_id = request.headers.get("x-request-id", str(uuid.uuid4()))

    if "is_visible" in data:
        await apply_semester_visibility_change(
            session,
            sem,
            data["is_visible"],
            actor=actor,
            request_id=request_id,
            source="admin_patch",
        )

    for field, value in data.items():
        if field == "is_visible":
            continue  # already applied by the helper above
        setattr(sem, field, value)

    await session.commit()
    await session.refresh(sem)

    count_stmt = select(func.count(PublicCertificate.id)).where(
        PublicCertificate.semester_id == semester_id
    )
    count = (await session.execute(count_stmt)).scalar_one()

    return _to_response(sem, count)


@router.delete("/{semester_id}", response_model=SemesterDeleteResponse)
async def delete_semester(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SemesterDeleteResponse:
    """Delete a semester (admin-initiated).

    Marks status='deleted', removes all public_certificates rows, and
    deletes all GCS objects under public/{semester_id}/. Audit row
    remains.

    If the deleted semester was active, automatically promotes the most
    recent non-deleted previous semester to active and flips all its
    certificates to is_visible=True. Returns the promoted semester's id
    (or null) so the caller can surface the outcome to the admin.
    """
    service = SemesterService(session=session)
    try:
        promoted_id = await service.delete(semester_id)
    except ValueError as exc:
        raise NotFoundError(str(exc))
    return SemesterDeleteResponse(promoted_semester_id=promoted_id)
