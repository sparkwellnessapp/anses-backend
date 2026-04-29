import uuid
from datetime import datetime

from sqlalchemy import JSON, Enum, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.import_job import ImportJobStatus

# JSONType: JSONB on Postgres, plain JSON on SQLite (for unit tests).
JSONType = JSON().with_variant(JSONB(), "postgresql")

SignJobMode = Enum(
    "override",
    "append",
    "skip_existing",
    name="sign_job_mode",
)


class SignJob(Base):
    """A single sign-and-upload job.

    The admin uploads unsigned PDFs, selects one or more consul signatures,
    and triggers a job. The job signs each PDF (stamping the chosen signature
    + the consulate seal), writes the result to GCS + Cloud SQL, and uploads
    it to a destination Drive folder.

    Mirrors the ImportJob pattern: background execution, batched progress
    flushes, same four-state lifecycle (pending → running → completed/failed).

    `signature_ids` stores the rotation order as determined by random.sample()
    at job start (not just the set of selected IDs), so the job is fully
    reproducible from DB state alone.
    """

    __tablename__ = "sign_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
    )

    semester_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("semesters.id", ondelete="CASCADE"),
        nullable=False,
    )

    drive_folder_id: Mapped[str] = mapped_column(String(255), nullable=False)

    # Ordered array of signature UUID strings — the rotation sequence
    # established by random.sample() at job start. Workers index into this
    # list using the atomic rotation counter in SignJobService.
    signature_ids: Mapped[list] = mapped_column(JSONType, nullable=False)

    # How to handle a DNI that already exists in this semester:
    #   override      → overwrite GCS/DB, delete+recreate the Drive file
    #   append        → overwrite GCS/DB, upload a new Drive file with (N+1) suffix
    #   skip_existing → leave everything untouched, count as skipped
    mode: Mapped[str] = mapped_column(
        SignJobMode,
        nullable=False,
        server_default="skip_existing",
    )

    # Four-state lifecycle, identical to ImportJob.
    status: Mapped[str] = mapped_column(
        ImportJobStatus,
        nullable=False,
        server_default="pending",
    )

    total_files: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )

    # Certs fully written to all three destinations: GCS + DB + Drive.
    # A Drive failure after GCS success increments error_count, not signed_count.
    signed_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    skipped_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    error_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )

    # Per-error records: [{filename, dni, error}, ...]
    error_details: Mapped[list[dict] | None] = mapped_column(
        JSONType, nullable=True
    )

    started_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)

    __table_args__ = (
        Index(
            "ix_sign_jobs_semester_started",
            "semester_id",
            "started_at",
        ),
    )
