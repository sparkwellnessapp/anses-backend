import uuid
from datetime import datetime

from sqlalchemy import Enum, JSON, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.import_job import ImportJobStatus

# JSONType: JSONB on Postgres, plain JSON on SQLite (for unit tests).
JSONType = JSON().with_variant(JSONB(), "postgresql")

SignJobType = Enum(
    "anses_sign", "caja_publish", "caja_local_sign",
    name="sign_job_type",
    create_type=False,
)


class SignJob(Base):
    """A single sign-and-upload job.

    Supports three job types (set via job_type column after migration 005):
      anses_sign      — sign PDFs and publish to Drive + GCS + DB (Path C)
      caja_publish    — publish pre-signed Caja PDFs without signing (Path B)
      caja_local_sign — sign Caja PDFs and return a ZIP download (Path A)

    Mirrors the ImportJob pattern: background execution, batched progress
    flushes, same four-state lifecycle (pending → running → completed/failed).

    `signature_ids` stores the rotation order as determined by random.sample()
    at job start (not just the set of selected IDs), so the job is fully
    reproducible from DB state alone. Nullable for caja_publish (no signing).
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

    job_type: Mapped[str] = mapped_column(
        SignJobType,
        nullable=False,
        server_default="anses_sign",
    )

    # Ordered array of signature UUID strings — the rotation sequence
    # established by random.sample() at job start. Nullable for caja_publish.
    signature_ids: Mapped[list | None] = mapped_column(JSONType, nullable=True)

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

    output_zip_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)

    __table_args__ = (
        Index(
            "ix_sign_jobs_semester_started",
            "semester_id",
            "started_at",
        ),
    )
