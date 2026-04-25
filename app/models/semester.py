from datetime import date, datetime

from sqlalchemy import Boolean, Date, Enum, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# Module-level Enum type so the same name is reused in migrations + ORM.
SemesterStatus = Enum(
    "active",
    "inactive",
    "deleted",
    name="semester_status",
)


class Semester(Base):
    """A single production cycle for certificates (e.g., "2026-S1").

    Semesters are the unit of lifecycle. Each goes through the states:
        active → inactive → deleted

    Transitions are triggered lazily by the admin importing a new semester,
    not by a cron job. See §6 of the PRD.

    The primary key is a natural string key (e.g., "2026-S1") rather than
    a UUID. The identifier carries semantic meaning, appears in GCS paths,
    and is how the admin refers to semesters mentally. A surrogate UUID
    would add indirection without benefit.
    """

    __tablename__ = "semesters"

    # Natural key. Format: "{YYYY}-S{1|2}". Enforced at the Pydantic
    # schema boundary, not by a DB check constraint (leaves room for
    # future formats like quarterly "2026-Q1" without a schema migration).
    id: Mapped[str] = mapped_column(String(16), primary_key=True)

    # Human-readable label shown in UI (e.g., "I Semestre 2026").
    label: Mapped[str] = mapped_column(String(255), nullable=False)

    # Inclusive date bounds of the semester. Used by the lifecycle
    # service to find "the previous semester" when importing a new one.
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)

    # Lifecycle state — where the semester is in its life cycle.
    status: Mapped[str] = mapped_column(
        SemesterStatus,
        nullable=False,
        server_default="active",
    )

    # Admin override — can the public see this semester's certs right now?
    # Independent from `status` because they answer different questions:
    # `status` is "where in life is this?", `is_visible` is "is it public
    # right now regardless of lifecycle?".
    is_visible: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
    )

    # The Drive folder this semester was imported from. Nullable because
    # a semester can be created before its import is configured.
    # Retained as audit trail and for re-imports.
    drive_folder_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
