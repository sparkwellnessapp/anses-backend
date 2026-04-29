import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

CertificateSource = Enum(
    "import",
    "manual",
    "signed",
    name="certificate_source",
)


class PublicCertificate(Base):
    """A single PDF available for public lookup by DNI.

    Deliberately separate from the pipeline repo's `certificates` table.
    That table tracks production-time concerns (batch lineage, signature
    used, Drive file ID, signed vs. unsigned copies). This one tracks
    distribution-time concerns (which semester, what's in GCS, is it
    visible). Merging them would force half the columns of either table
    to be nullable and context-dependent.
    """

    __tablename__ = "public_certificates"

    # UUID generated Python-side (uuid.uuid4) so the model is
    # dialect-agnostic. The migration additionally sets a Postgres
    # server_default of gen_random_uuid() so raw SQL inserts still
    # get a valid ID without relying on the ORM.
    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
    )

    # Natural-key FK → semesters.id. CASCADE because deleting a semester
    # (hard delete during age-out) should remove its certificates.
    semester_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("semesters.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Normalized DNI: exactly 8 digits, zero-padded. The `String(8)`
    # width is a schema-level assertion that the normalization contract
    # at system boundaries has been upheld. See services/dni.py.
    dni: Mapped[str] = mapped_column(String(8), nullable=False)

    # GCS object path, e.g., "public/2026-S1/06897304.pdf". Kept denormalized
    # rather than reconstructing it at read time — decouples storage layout
    # from DB records if the path convention ever changes.
    gcs_path: Mapped[str] = mapped_column(String(500), nullable=False)

    # How the certificate got here: bulk import from Drive, or one-off
    # manual upload by an admin. Useful for debugging and admin UI filters.
    source: Mapped[str] = mapped_column(CertificateSource, nullable=False)

    # Per-certificate visibility. Effective public visibility is:
    #   semester.status = 'active'
    #   AND public_certificate.is_visible = TRUE
    # semester.is_visible is a cascade trigger, not a lookup filter.
    is_visible: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
    )

    # File size in bytes. Primarily a diagnostic aid: lets the admin
    # spot failed downloads (2 KB when the rest are 150 KB) at a glance.
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )

    # Bumped by the DB trigger trg_public_certificates_updated_at on every
    # UPDATE. The ORM onupdate handles single-row PATCH calls; the trigger
    # covers bulk __table__.update() calls that bypass the ORM layer.
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        # One certificate per DNI per semester. Guarantees import idempotency
        # and makes manual-upload overwrite semantics unambiguous.
        UniqueConstraint(
            "semester_id",
            "dni",
            name="uq_public_certificates_semester_dni",
        ),
        # Public lookup path: WHERE dni = ? AND semester_id IN (active visible ones).
        # (dni, semester_id) is the right order — the DNI filter is always present
        # and more selective than the semester filter.
        Index(
            "ix_public_certificates_dni_semester",
            "dni",
            "semester_id",
        ),
    )
