import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ImportTriggerRequest(BaseModel):
    """Body for POST /api/admin/semesters/{id}/import."""

    drive_folder_id: str = Field(..., min_length=1, max_length=255)
    mode: Literal["skip_existing", "replace"] = "skip_existing"


class ImportJobErrorEntry(BaseModel):
    """Schema-shape for a single error in error_details JSON.

    Documenting it as a typed Pydantic model rather than `dict` makes
    the contract explicit for the frontend and for anyone reading code.
    """

    filename: str | None = None
    dni: str | None = None
    error: str


class ImportJobResponse(BaseModel):
    """Full status of an import job — what the polling endpoint returns."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    semester_id: str
    drive_folder_id: str
    mode: str
    status: str
    total_files: int
    imported_count: int
    skipped_count: int
    error_count: int
    error_details: list[dict] | None
    started_at: datetime
    completed_at: datetime | None
