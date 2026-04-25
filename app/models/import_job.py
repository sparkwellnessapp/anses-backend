import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

# Uses JSONB on Postgres (indexable, efficient), falls back to JSON on
# SQLite for unit tests. The production path always hits JSONB.
JSONType = JSON().with_variant(JSONB(), "postgresql")

from app.models.base import Base

ImportJobStatus = Enum(
    "pending",
    "running",
    "completed",
    "failed",
    name="import_job_status",
)

ImportJobMode = Enum(
    "skip_existing",
    "replace",
    name="import_job_mode",
)


class ImportJob(Base):
    """A single Drive → GCS import operation.

    Imports are long-running (minutes) and can fail partially. They are
    first-class entities with their own state, history, and error surface.
    Stuffing this into columns on `semesters` would force the semester
    row to carry stale job state across time; an import is an event, a
    semester is an entity.
    """

    __tablename__ = "import_jobs"

    # UUID generated Python-side (uuid.uuid4) for cross-dialect support.
    # The migration sets a Postgres server_default of gen_random_uuid()
    # as a belt-and-suspenders guarantee for raw SQL inserts.
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
    )

    semester_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("semesters.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Snapshot of the folder ID used for this specific run. Kept on the
    # job (not read through from `semesters`) because the semester's
    # folder ID may change between runs.
    drive_folder_id: Mapped[str] = mapped_column(String(255), nullable=False)

    # Import behavior when a (semester_id, dni) already exists:
    #   - skip_existing: leave existing certificate untouched
    #   - replace: overwrite GCS object and update DB row
    mode: Mapped[str] = mapped_column(
        ImportJobMode,
        nullable=False,
        server_default="skip_existing",
    )

    status: Mapped[str] = mapped_column(
        ImportJobStatus,
        nullable=False,
        server_default="pending",
    )

    # Counters — updated incrementally during the run so the frontend's
    # polling can show live progress.
    total_files: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    imported_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    # Heterogeneous error records, e.g.:
    #   [{"filename": "README.pdf", "error": "invalid_dni_format"},
    #    {"filename": "06.897.304.pdf", "error": "drive_download_failed: ..."}]
    # JSONB rather than a normalized errors table because the shape is
    # irregular and the data is read only by humans debugging.
    error_details: Mapped[list[dict] | None] = mapped_column(JSONType, nullable=True)

    started_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        # Admin UI query pattern: "show me import jobs for this semester,
        # most recent first".
        Index(
            "ix_import_jobs_semester_started",
            "semester_id",
            "started_at",
        ),
    )
