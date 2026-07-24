"""Path A: Caja sign and download locally.

Polling uses the existing GET /api/admin/sign-jobs/{job_id} endpoint.
When the job reaches status='completed', output_zip_url contains the
download link for the signed ZIP.
"""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.database import SessionLocal, get_session
from app.errors import NotFoundError
from app.models import Semester
from app.schemas.local_sign import CajaSignPreviewResponse
from app.schemas.sign_job import SignJobResponse

router = APIRouter(
    prefix="/api/admin", tags=["admin", "local-sign"],
    dependencies=[Depends(require_admin)],
)


def _get_service():
    from app.services.drive_uploader import get_drive_credentials
    from app.services.local_sign_service import LocalSignService
    return LocalSignService(session_factory=SessionLocal, credentials=get_drive_credentials())


@router.post(
    "/semesters/{semester_id}/caja-sign/preview",
    response_model=CajaSignPreviewResponse,
)
async def preview_caja_sign(
    semester_id: str,
    files: Annotated[list[UploadFile], File()],
    signature_ids: Annotated[str, Form()],
) -> CajaSignPreviewResponse:
    sig_ids = json.loads(signature_ids)
    pdf_files = [(u.filename or "", await u.read()) for u in files]
    result = await _get_service().preview(pdf_files, sig_ids)
    return CajaSignPreviewResponse(**result)


@router.post(
    "/semesters/{semester_id}/caja-sign",
    response_model=SignJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_caja_sign(
    semester_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    files: Annotated[list[UploadFile], File()],
    signature_ids: Annotated[str, Form()],
) -> SignJobResponse:
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    sig_ids = json.loads(signature_ids)
    pdf_files = [(u.filename or "", await u.read()) for u in files]
    job = await _get_service().submit(
        semester_id=semester_id,
        pdf_files=pdf_files,
        signature_ids=sig_ids,
    )
    return SignJobResponse.model_validate(job)
