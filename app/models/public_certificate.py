import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

CertificateSource = Enum(
    "import",
    "manual",
    "signed",
    "caja_unsigned",
    name="certificate_source",
)

DocumentType = Enum("anses", "caja", name="document_type")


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

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
    )

    semester_id: Mapped[str] = mapped_column(
        String(16),
        ForeignKey("semesters.id", ondelete="CASCADE"),
        nullable=False,
    )

    dni: Mapped[str] = mapped_column(String(8), nullable=False)

    gcs_path: Mapped[str] = mapped_column(String(500), nullable=False)

    source: Mapped[str] = mapped_column(CertificateSource, nullable=False)

    # ANSES sign jobs produce 'anses' certs; Caja paths produce 'caja' certs.
    document_type: Mapped[str] = mapped_column(
        DocumentType,
        nullable=False,
        server_default="anses",
    )

    is_visible: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
    )

    file_size: Mapped[int] = mapped_column(Integer, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        # Public lookup path: WHERE dni = ? AND semester_id IN (active visible ones).
        Index(
            "ix_public_certificates_dni_semester",
            "dni",
            "semester_id",
        ),
    )
