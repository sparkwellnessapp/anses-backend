"""Path B: Caja publish-without-signing endpoints.

Polling reuses GET /api/admin/sign-jobs/{job_id} from sign_jobs.py.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import SessionLocal, get_session
from app.errors import ConflictError, NotFoundError
from app.models import Semester, SignJob
from app.schemas.sign_job import SignJobResponse

router = APIRouter(
    prefix="/api/admin", tags=["admin", "publish-jobs"],
    dependencies=[Depends(require_admin)],
)


def _get_service():
    from app.services.drive_uploader import get_drive_credentials
    from app.services.publish_job_service import PublishJobService
    return PublishJobService(session_factory=SessionLocal, credentials=get_drive_credentials())


@router.post("/semesters/{semester_id}/publish/preview")
async def preview_publish_job(
    semester_id: str,
    files: Annotated[list[UploadFile], File()],
    drive_folder_id: Annotated[str, Form(min_length=1, max_length=255)],
) -> dict:
    pdf_files = [(u.filename or "", await u.read()) for u in files]
    return await _get_service().preview(drive_folder_id=drive_folder_id, pdf_files=pdf_files)


@router.post(
    "/semesters/{semester_id}/publish",
    response_model=SignJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_publish_job(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    files: Annotated[list[UploadFile], File()],
    drive_folder_id: Annotated[str, Form(min_length=1, max_length=255)],
) -> SignJobResponse:
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    in_flight = (
        await session.execute(
            select(SignJob.id)
            .where(SignJob.semester_id == semester_id, SignJob.status.in_(("pending", "running")))
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_flight:
        raise ConflictError("A job is already in progress for this semester", code="job_in_progress")

    pdf_files = [(u.filename or "", await u.read()) for u in files]
    job = await _get_service().submit(
        semester_id=semester_id, drive_folder_id=drive_folder_id, pdf_files=pdf_files
    )
    return SignJobResponse.model_validate(job)
