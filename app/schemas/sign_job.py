import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class SignJobErrorEntry(BaseModel):
    """One error record inside sign_jobs.error_details.

    Mirrors ImportJobErrorEntry — same shape so the frontend's error-list
    component can handle both job types with the same renderer.
    """

    filename: str | None = None
    dni: str | None = None
    error: str


class SignJobResponse(BaseModel):
    """Full status of a sign job — returned by the submit and polling endpoints.

    `signed_count` means all three destinations were written: GCS + DB + Drive.
    A cert that signed successfully but failed Drive upload after all retries
    increments `error_count`, not `signed_count`.

    `output_zip_url` is populated for caja_local_sign jobs on completion —
    it holds a short-lived GCS signed URL for the admin to download the ZIP.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    semester_id: str
    drive_folder_id: str
    signature_ids: list[str] | None
    status: str
    total_files: int
    signed_count: int
    skipped_count: int
    error_count: int
    error_details: list[dict] | None
    started_at: datetime
    completed_at: datetime | None
    output_zip_url: str | None = None


class RotationEntry(BaseModel):
    """How many certs one signature is assigned in a preview's rotation breakdown."""

    signature_id: str
    signature_name: str
    count: int


class SignJobPreviewResponse(BaseModel):
    """Synchronous preview before a sign job is committed.

    Computed by POST /api/admin/semesters/{id}/sign/preview with no DB
    writes. The frontend renders this as a summary card; the admin reviews
    it and either goes back to adjust inputs or confirms to start the job.

    `drive_folder_name` is the human-readable name fetched from the Drive
    API — what the admin can actually recognise.
    """

    file_count: int
    rotation_breakdown: list[RotationEntry]
    drive_folder_name: str
    drive_folder_valid: bool
    drive_folder_writable: bool


class SignJobTriggerRequest(BaseModel):
    """Extracted form fields for the sign job submit endpoint."""

    drive_folder_id: str = Field(..., min_length=1, max_length=255)
    signature_ids: list[str] = Field(..., min_length=1)
