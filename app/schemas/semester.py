import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# "{YYYY}-S{1|2}" — current convention. The PRD reserves room to grow
# (e.g., quarterly "2026-Q1") by validating at this layer rather than
# at the DB level. To extend, broaden this pattern.
_SEMESTER_ID_PATTERN = re.compile(r"^\d{4}-S[12]$")


class SemesterCreate(BaseModel):
    """Input for POST /api/admin/semesters.

    All fields required at creation time except drive_folder_id, which
    can be added later via PATCH (admins sometimes create the semester
    record before the Drive folder is ready).
    """

    id: str = Field(..., max_length=16, description="e.g., '2026-S1'")
    label: str = Field(..., min_length=1, max_length=255)
    start_date: date
    end_date: date
    drive_folder_id: str | None = Field(default=None, max_length=255)

    @field_validator("id")
    @classmethod
    def _validate_id_format(cls, v: str) -> str:
        if not _SEMESTER_ID_PATTERN.match(v):
            raise ValueError(
                f"Semester id must match pattern YYYY-S1 or YYYY-S2; got {v!r}"
            )
        return v

    @model_validator(mode="after")
    def _validate_date_range(self) -> "SemesterCreate":
        if self.end_date <= self.start_date:
            raise ValueError(
                f"end_date {self.end_date} must be after start_date {self.start_date}"
            )
        return self


class SemesterUpdate(BaseModel):
    """Input for PATCH /api/admin/semesters/{id}.

    All fields optional. Only fields that are explicitly set get applied;
    `None` is a meaningful "clear this field" only for `drive_folder_id`.

    `id`, `start_date`, `end_date` are immutable after creation —
    changing them would invalidate GCS paths and lifecycle logic.
    """

    label: str | None = Field(default=None, min_length=1, max_length=255)
    status: Literal["active", "inactive", "deleted"] | None = None
    is_visible: bool | None = None
    drive_folder_id: str | None = Field(default=None, max_length=255)


class SemesterResponse(BaseModel):
    """Output for any endpoint returning a semester.

    Includes `certificate_count` — the number of public_certificates
    rows for this semester. Computed by the router via a JOIN+GROUP BY
    in list queries, or a single COUNT in single-fetch queries.
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    label: str
    start_date: date
    end_date: date
    status: str
    is_visible: bool
    drive_folder_id: str | None
    certificate_count: int
    created_at: datetime
    updated_at: datetime


class SemesterDeleteResponse(BaseModel):
    """Response body for DELETE /api/admin/semesters/{id}.

    promoted_semester_id: the id of the semester that was automatically
    promoted to active, or None if no promotion occurred (deleted semester
    was inactive, no previous semester existed, or the semester was already
    deleted).
    """

    promoted_semester_id: str | None
