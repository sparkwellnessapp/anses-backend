"""Admin sign-job routes.

Three-endpoint flow:
  1. POST /semesters/{id}/sign/preview  — sync preview, no DB writes
  2. POST /semesters/{id}/sign          — submit job, fires background runner
  3. GET  /sign-jobs/{job_id}           — poll job status
  4. GET  /semesters/{id}/sign-jobs     — list jobs for a semester

Files arrive as multipart/form-data. `signature_ids` is a JSON array
sent as a form string: '["uuid1", "uuid2"]'.
"""

import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import SessionLocal, get_session
from app.errors import ConflictError, NotFoundError, ValidationError
from app.models import Semester, SignJob
from app.schemas.sign_job import SignJobPreviewResponse, SignJobResponse

router = APIRouter(
    prefix="/api/admin",
    tags=["admin", "sign-jobs"],
    dependencies=[Depends(require_admin)],
)

_VALID_MODES = {"override", "append", "skip_existing"}


def _parse_signature_ids(raw: str) -> list[str]:
    try:
        ids = json.loads(raw)
    except json.JSONDecodeError:
        raise ValidationError("signature_ids must be a valid JSON array")
    if not isinstance(ids, list) or not ids:
        raise ValidationError("signature_ids must be a non-empty JSON array")
    for item in ids:
        if not isinstance(item, str):
            raise ValidationError("Each entry in signature_ids must be a string UUID")
        try:
            uuid.UUID(item)
        except ValueError:
            raise ValidationError(f"Invalid UUID in signature_ids: {item!r}")
    return ids


def _get_service(credentials=None):
    from app.services.drive_uploader import get_drive_credentials
    from app.services.sign_job_service import SignJobService

    if credentials is None:
        credentials = get_drive_credentials()
    return SignJobService(session_factory=SessionLocal, credentials=credentials)


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


@router.post(
    "/semesters/{semester_id}/sign/preview",
    response_model=SignJobPreviewResponse,
)
async def preview_sign_job(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    files: Annotated[list[UploadFile], File()],
    drive_folder_id: Annotated[str, Form(min_length=1, max_length=255)],
    signature_ids: Annotated[str, Form()],
    mode: Annotated[str, Form()] = "skip_existing",
) -> SignJobPreviewResponse:
    """Return a preview summary — no DB/GCS writes.

    The admin reviews the breakdown (file count, collision count, rotation
    distribution, Drive folder info) before confirming the sign job.
    """
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    if mode not in _VALID_MODES:
        raise ValidationError(f"mode must be one of {sorted(_VALID_MODES)}")

    sig_ids = _parse_signature_ids(signature_ids)

    pdf_files: list[tuple[str, bytes]] = []
    for upload in files:
        data = await upload.read()
        pdf_files.append((upload.filename or "", data))

    service = _get_service()
    return await service.preview(
        semester_id=semester_id,
        pdf_files=pdf_files,
        signature_ids=sig_ids,
        drive_folder_id=drive_folder_id,
        mode=mode,
    )


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------


@router.post(
    "/semesters/{semester_id}/sign",
    response_model=SignJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_sign_job(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    files: Annotated[list[UploadFile], File()],
    drive_folder_id: Annotated[str, Form(min_length=1, max_length=255)],
    signature_ids: Annotated[str, Form()],
    mode: Annotated[str, Form()] = "skip_existing",
) -> SignJobResponse:
    """Start a sign-and-upload job for the given semester.

    Rejects if the semester doesn't exist or a sign job is already running.
    Returns the pending SignJob immediately; work runs in the background.
    """
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    if mode not in _VALID_MODES:
        raise ValidationError(f"mode must be one of {sorted(_VALID_MODES)}")

    sig_ids = _parse_signature_ids(signature_ids)

    # Semester-level lock: reject if a sign job is already in flight.
    in_flight = (
        await session.execute(
            select(SignJob.id)
            .where(
                SignJob.semester_id == semester_id,
                SignJob.status.in_(("pending", "running")),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_flight is not None:
        raise ConflictError(
            f"A sign job is already in progress for semester {semester_id}",
            code="sign_job_in_progress",
        )

    pdf_files: list[tuple[str, bytes]] = []
    for upload in files:
        data = await upload.read()
        pdf_files.append((upload.filename or "", data))

    service = _get_service()
    job = await service.submit(
        semester_id=semester_id,
        pdf_files=pdf_files,
        signature_ids=sig_ids,
        drive_folder_id=drive_folder_id,
        mode=mode,
    )
    return SignJobResponse.model_validate(job)


# ---------------------------------------------------------------------------
# Polling
# ---------------------------------------------------------------------------


@router.get("/sign-jobs/{job_id}", response_model=SignJobResponse)
async def get_sign_job(
    job_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SignJobResponse:
    """Poll a sign job's current status.

    Frontend polls every ~2 seconds until status ∈ {completed, failed}.
    """
    job = await session.get(SignJob, job_id)
    if job is None:
        raise NotFoundError(f"Sign job {job_id} not found")
    return SignJobResponse.model_validate(job)


@router.get(
    "/semesters/{semester_id}/sign-jobs",
    response_model=list[SignJobResponse],
)
async def list_sign_jobs(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[SignJobResponse]:
    """All sign jobs for a semester, newest first."""
    rows = (
        await session.execute(
            select(SignJob)
            .where(SignJob.semester_id == semester_id)
            .order_by(SignJob.started_at.desc())
        )
    ).scalars().all()
    return [SignJobResponse.model_validate(r) for r in rows]
