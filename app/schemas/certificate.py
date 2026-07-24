import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CertificateUploadResponse(BaseModel):
    """Response after admin uploads a single certificate manually."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    semester_id: str
    dni: str
    gcs_path: str
    source: str
    is_visible: bool
    file_size: int
    created_at: datetime
    updated_at: datetime


class CertificateResponse(BaseModel):
    """Admin-facing certificate row (with full metadata)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    semester_id: str
    dni: str
    gcs_path: str
    source: str
    is_visible: bool
    file_size: int
    created_at: datetime
    updated_at: datetime


class CertificateUpdate(BaseModel):
    """PATCH input for a single certificate.

    Only is_visible is mutable. semester_id and dni are part of the
    record's identity (and back the unique constraint); changing them
    would mean "this is now a different certificate."
    """

    is_visible: bool | None = None


class CertificateBulkVisibilityRequest(BaseModel):
    """Bulk update request — apply one is_visible value to many certificates."""

    ids: list[uuid.UUID] = Field(..., min_length=1, max_length=500)
    is_visible: bool


class CertificateBulkDeleteRequest(BaseModel):
    """Bulk delete request — hard-delete many certificates by id."""

    ids: list[uuid.UUID] = Field(..., min_length=1, max_length=500)


class CertificateBulkResponse(BaseModel):
    """Common response for bulk operations."""

    affected: int


class PublicCertificateResult(BaseModel):
    """One result entry for the public DNI lookup endpoint.

    Contains a short-lived signed download URL. The URL is the only
    way the citizen retrieves the PDF — the GCS bucket is private.
    """

    id: uuid.UUID  # stable identity — used as React key on the frontend
    semester_id: str
    semester_label: str
    dni: str
    document_type: str  # "anses" or "caja"
    download_url: str
    expires_at: datetime


class PublicLookupResponse(BaseModel):
    """Top-level response for GET /api/public/certificates."""

    results: list[PublicCertificateResult]


class AdminDownloadResponse(BaseModel):
    """Response for admin's per-certificate download endpoint.

    Distinct from PublicCertificateResult: admins can preview any
    certificate regardless of visibility flags, so this skips the
    semester_label / DNI fields the public surface shows alongside
    the URL. The admin already has full row context in the table.
    """

    download_url: str
    expires_at: datetime
