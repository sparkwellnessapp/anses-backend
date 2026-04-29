import uuid
from datetime import datetime

from sqlalchemy import Boolean, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Signature(Base):
    """A consul signature image asset stored in GCS.

    Each row represents one pre-cropped PNG signature (with transparent
    background) that the sign-job service can stamp onto certificates.
    The actual image bytes live in GCS at `gcs_path`; this table stores
    only the metadata needed for asset management and job assignment.

    Soft-deleted via `is_active=False` (hard-deleted from both GCS and
    DB by the DELETE /api/admin/signatures/{id} endpoint).
    """

    __tablename__ = "consul_signatures"

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True,
        default=uuid.uuid4,
    )

    # Human-readable display name shown in admin UI and preview breakdowns,
    # e.g. "Damián Yazlle — Cónsul Adjunto".
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    # GCS object path, e.g. "assets/signatures/{uuid}.png".
    # Kept explicit rather than reconstructed to decouple storage layout
    # from DB records (same rationale as PublicCertificate.gcs_path).
    gcs_path: Mapped[str] = mapped_column(String(500), nullable=False)

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default="true",
    )

    created_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        nullable=False,
    )

    # Bumped by trg_consul_signatures_updated_at (created in migration 003).
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
