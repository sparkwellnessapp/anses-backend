"""Admin certificate management routes."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import require_admin
from app.routers.admin.audit import log_visibility_change
from app.config import settings
from app.database import get_session
from app.errors import ConflictError, NotFoundError, ValidationError
from app.models import PublicCertificate, Semester
from app.schemas.certificate import (
    AdminDownloadResponse,
    CertificateBulkDeleteRequest,
    CertificateBulkResponse,
    CertificateBulkVisibilityRequest,
    CertificateResponse,
    CertificateUpdate,
    CertificateUploadResponse,
)
from app.services.dni import InvalidDNIError, normalize_dni
from app.services.drive_importer import (
    PDFValidationError,
    validate_pdf_bytes,
)
from app.services.gcs_client import (
    delete_prefix as gcs_delete_prefix,
    generate_signed_url as gcs_generate_signed_url,
    object_exists as gcs_object_exists,
    upload_bytes as gcs_upload_bytes,
)

router = APIRouter(
    prefix="/api/admin/certificates",
    tags=["admin", "certificates"],
    dependencies=[Depends(require_admin)],
)


@router.get("", response_model=list[CertificateResponse])
async def list_certificates(
    session: Annotated[AsyncSession, Depends(get_session)],
    semester_id: str | None = Query(default=None),
    dni: str | None = Query(default=None),
    is_visible: bool | None = Query(default=None),
) -> list[CertificateResponse]:
    """List certificates filtered by semester / DNI / visibility.

    All filters optional. DNI is normalized before matching.
    """
    stmt = select(PublicCertificate).order_by(
        PublicCertificate.semester_id.desc(),
        PublicCertificate.dni.asc(),
    )
    if semester_id is not None:
        stmt = stmt.where(PublicCertificate.semester_id == semester_id)
    if dni is not None:
        try:
            normalized = normalize_dni(dni)
        except InvalidDNIError as exc:
            raise ValidationError(str(exc), code="invalid_dni")
        stmt = stmt.where(PublicCertificate.dni == normalized)
    if is_visible is not None:
        stmt = stmt.where(PublicCertificate.is_visible == is_visible)

    result = await session.execute(stmt)
    return [CertificateResponse.model_validate(c) for c in result.scalars()]


@router.post(
    "/upload",
    response_model=CertificateUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_certificate(
    session: Annotated[AsyncSession, Depends(get_session)],
    semester_id: Annotated[str, Form()],
    dni: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    replace: bool = Query(default=False),
) -> CertificateUploadResponse:
    """Manual single-PDF upload by admin.

    Errors with 409 if a certificate already exists for (semester_id, dni)
    unless ?replace=true is passed.
    """
    # Validate semester
    sem = await session.get(Semester, semester_id)
    if sem is None:
        raise NotFoundError(f"Semester {semester_id!r} not found")

    # Normalize DNI
    try:
        normalized_dni = normalize_dni(dni)
    except InvalidDNIError as exc:
        raise ValidationError(str(exc), code="invalid_dni")

    # Read and validate file bytes
    data = await file.read()
    try:
        validate_pdf_bytes(data)
    except PDFValidationError as exc:
        raise ValidationError(str(exc), code="invalid_pdf")

    # Check for existing certificate
    existing_stmt = select(PublicCertificate).where(
        PublicCertificate.semester_id == semester_id,
        PublicCertificate.dni == normalized_dni,
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()

    if existing is not None and not replace:
        raise ConflictError(
            f"Certificate already exists for DNI {normalized_dni} in semester "
            f"{semester_id}. Use ?replace=true to overwrite.",
            code="certificate_exists",
        )

    gcs_path = f"public/{semester_id}/{normalized_dni}.pdf"

    # Upload to GCS first; if DB insert fails afterward, we have an
    # orphaned object but no broken DB state. Reverse order would mean
    # a DB row pointing at nothing.
    import asyncio

    await asyncio.to_thread(gcs_upload_bytes, gcs_path, data, "application/pdf")

    if existing is not None:
        # Replace path: update the existing row in place.
        existing.gcs_path = gcs_path
        existing.file_size = len(data)
        existing.source = "manual"
        existing.is_visible = True
        await session.commit()
        await session.refresh(existing)
        return CertificateUploadResponse.model_validate(existing)

    cert = PublicCertificate(
        semester_id=semester_id,
        dni=normalized_dni,
        gcs_path=gcs_path,
        source="manual",
        is_visible=True,
        file_size=len(data),
    )
    session.add(cert)
    await session.commit()
    await session.refresh(cert)
    return CertificateUploadResponse.model_validate(cert)


@router.get(
    "/{certificate_id}/download",
    response_model=AdminDownloadResponse,
)
async def download_certificate(
    certificate_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdminDownloadResponse:
    """Admin signed-URL download — bypasses public visibility filters.

    Distinct from the public lookup endpoint:
      - Public flow filters by semester.status='active' AND
        certificate.is_visible. An admin previewing what they're
        about to hide or delete needs to see the file regardless.
      - The endpoint requires admin auth (handled at router level)
        and returns the same V4 signed URL with the same 15-minute
        TTL as the public flow, so on the GCS side the request is
        indistinguishable.
    """
    import asyncio
    from datetime import datetime, timedelta, timezone

    cert = await session.get(PublicCertificate, certificate_id)
    if cert is None:
        raise NotFoundError(f"Certificate {certificate_id} not found")

    url = await asyncio.to_thread(gcs_generate_signed_url, cert.gcs_path)
    expires_at = datetime.now(timezone.utc) + timedelta(
        minutes=settings.signed_url_expiry_minutes
    )
    return AdminDownloadResponse(download_url=url, expires_at=expires_at)


@router.patch("/{certificate_id}", response_model=CertificateResponse)
async def update_certificate(
    certificate_id: uuid.UUID,
    body: CertificateUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
    request: Request,
    actor: Annotated[str, Depends(require_admin)],
) -> CertificateResponse:
    cert = await session.get(PublicCertificate, certificate_id)
    if cert is None:
        raise NotFoundError(f"Certificate {certificate_id} not found")

    data = body.model_dump(exclude_unset=True)

    if "is_visible" in data:
        log_visibility_change(
            entity_type="certificate",
            entity_id=str(certificate_id),
            from_value=cert.is_visible,
            to_value=data["is_visible"],
            actor=actor,
            request_id=request.headers.get("x-request-id", str(uuid.uuid4())),
        )

    for field, value in data.items():
        setattr(cert, field, value)

    await session.commit()
    await session.refresh(cert)
    return CertificateResponse.model_validate(cert)


@router.patch("/bulk/visibility", response_model=CertificateBulkResponse)
async def bulk_update_visibility(
    body: CertificateBulkVisibilityRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    request: Request,
    actor: Annotated[str, Depends(require_admin)],
) -> CertificateBulkResponse:
    """Bulk visibility toggle.

    Single UPDATE statement; affects only the rows whose IDs match.
    from_value is logged as None — a pre-fetch would add an extra round
    trip for every bulk call. The to_value + IDs are sufficient to
    reconstruct what happened.
    """
    stmt = (
        PublicCertificate.__table__.update()
        .where(PublicCertificate.id.in_(body.ids))
        .values(is_visible=body.is_visible)
    )
    result = await session.execute(stmt)
    await session.commit()

    request_id = request.headers.get("x-request-id", str(uuid.uuid4()))
    for cert_id in body.ids:
        log_visibility_change(
            entity_type="certificate",
            entity_id=str(cert_id),
            from_value=None,
            to_value=body.is_visible,
            actor=actor,
            request_id=request_id,
        )

    return CertificateBulkResponse(affected=result.rowcount or 0)


@router.delete("/bulk", response_model=CertificateBulkResponse)
async def bulk_delete_certificates(
    body: CertificateBulkDeleteRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CertificateBulkResponse:
    """Bulk hard-delete by IDs.

    Loads rows to capture GCS paths before deletion, then deletes DB
    rows, then GCS objects (best-effort).
    """
    import asyncio
    import logging

    log = logging.getLogger(__name__)

    stmt = select(PublicCertificate).where(PublicCertificate.id.in_(body.ids))
    rows = (await session.execute(stmt)).scalars().all()
    gcs_paths = [r.gcs_path for r in rows]

    delete_stmt = PublicCertificate.__table__.delete().where(
        PublicCertificate.id.in_(body.ids)
    )
    result = await session.execute(delete_stmt)
    await session.commit()

    for path in gcs_paths:
        try:
            await asyncio.to_thread(gcs_delete_prefix, path)
        except Exception:
            log.exception("Failed to delete GCS object %s", path)

    return CertificateBulkResponse(affected=result.rowcount or 0)


@router.delete("/{certificate_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_certificate(
    certificate_id: uuid.UUID,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Hard-delete a single certificate: GCS object + DB row.

    GCS deletion is best-effort (matches the lifecycle convention).
    """
    cert = await session.get(PublicCertificate, certificate_id)
    if cert is None:
        raise NotFoundError(f"Certificate {certificate_id} not found")

    gcs_path = cert.gcs_path

    await session.delete(cert)
    await session.commit()

    # Best-effort GCS cleanup. Single-object equivalent of delete_prefix.
    import asyncio
    import logging

    log = logging.getLogger(__name__)
    try:
        # Reuse delete_prefix with the exact path — for a single object,
        # this is one list + one delete call. Acceptable.
        await asyncio.to_thread(gcs_delete_prefix, gcs_path)
    except Exception:
        log.exception(
            "Failed to delete GCS object %s after DB row removal", gcs_path
        )
